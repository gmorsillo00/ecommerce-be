"""Dati dimostrativi di **Aurelia** — pelletteria femminile di fascia alta.

Questo modulo è **dichiarativo**: nessun accesso al database, nessun side effect.
`app/seed/run.py` lo traduce in righe idempotenti.

Il posizionamento decide i dati: borse da donna che si tengono dieci anni, non una
stagione. Di conseguenza le descrizioni parlano di **pellame, lavorazione e uso reale**
(chi spende 600 € vuole sapere com'è fatta e quanto pesa), gli `attributes` sono misure
verificabili e il catalogo è diviso in quattro linee riconoscibili:

- **Aurelia Sartoria** — costruzioni strutturate in vitello e saffiano, cucite a mano;
- **Aurelia Nappa** — pelli morbide senza rinforzi, nappa e camoscio;
- **Aurelia Sera** — clutch e mini, catene e fodere in raso;
- **Aurelia Numerata** — edizioni numerate a tiratura chiusa (i «drop»).

Convenzioni rispettate (CLAUDE.md, docs/API_CONTRACT.md):

- ogni importo è un **intero in centesimi**, IVA inclusa (prezzi al pubblico italiani);
- le aliquote sono in **basis point**: qui è **2200 (22%) su tutto**, la pelletteria non
  ha aliquote agevolate;
- le immagini usano URL **deterministiche** di picsum (`seed/<slug>-<n>`): ricaricare il
  seed non cambia le foto, quindi le schermate restano stabili tra due esecuzioni.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.config import settings

# --- identità del marchio -------------------------------------------------------------------

#: Il nome del negozio e i contatti finiscono in `store_settings`, che è ciò che
#: `/store/settings` e `services/pricing.py` leggono per primo (con fallback su
#: `app.core.config.settings`). Sono letterali qui perché `app/core/config.py` non
#: appartiene a questo modulo: l'allineamento dei suoi default è segnalato nel report.
STORE_NAME = "Aurelia"
STORE_TAGLINE = "Borse in pelle da tenere dieci anni"
SUPPORT_EMAIL = "clienti@aurelia.test"
#: 300 €: sotto quella cifra ci sono solo i pezzi d'ingresso, sopra la spedizione
#: assicurata è inclusa. Una soglia da 59 € su un catalogo che parte da 240 € non
#: significherebbe nulla.
FREE_SHIPPING_THRESHOLD_CENTS = 30_000

# --- immagini -------------------------------------------------------------------------------

#: Suffissi usati per il testo alternativo, in ordine di posizione. Descrivono *cosa* si
#: vede: un `alt` come «foto 2» non serve a nessuno con uno screen reader.
_ALT_HINTS = (
    "vista frontale",
    "dettaglio della pelle e delle cuciture",
    "indossata a spalla",
    "interni e scomparti",
)


def image_url(slug: str, position: int) -> str:
    """URL deterministica: lo stesso slug e la stessa posizione danno sempre la stessa foto."""
    return f"https://picsum.photos/seed/{slug}-{position}/800/800"


def image_alt(name: str, position: int) -> str:
    hint = _ALT_HINTS[(position - 1) % len(_ALT_HINTS)]
    return f"{name} — {hint}"


# --- specifiche -----------------------------------------------------------------------------


@dataclass(frozen=True)
class CategorySpec:
    slug: str
    name: str
    description: str
    position: int


@dataclass(frozen=True)
class OptionValueSpec:
    value: str
    hex_color: str | None = None


@dataclass(frozen=True)
class OptionSpec:
    name: str
    values: tuple[OptionValueSpec, ...]


@dataclass(frozen=True)
class VariantSpec:
    sku: str
    #: Valori delle opzioni **nello stesso ordine** in cui sono dichiarate su `ProductSpec.options`.
    options: tuple[str, ...] = ()
    price_cents: int = 0
    compare_at_cents: int | None = None
    stock_on_hand: int = 0
    weight_grams: int | None = None
    low_stock_threshold: int = 5
    #: Quale immagine del prodotto usare come miniatura della variante (1-based).
    image_index: int = 1

    @property
    def label(self) -> str:
        """Etichetta leggibile, es. «Nero / Media». Senza opzioni: «Unica»."""
        return " / ".join(self.options) if self.options else "Unica"


@dataclass(frozen=True)
class ProductSpec:
    slug: str
    name: str
    subtitle: str
    description: str
    brand: str
    category_slug: str
    attributes: dict[str, str]
    variants: tuple[VariantSpec, ...]
    options: tuple[OptionSpec, ...] = ()
    images: int = 3
    tax_rate_bp: int = 2200
    is_featured: bool = False
    #: Peso relativo nelle vendite: governa la forma del grafico «prodotti più venduti».
    popularity: int = 4
    #: Giorni fa in cui il prodotto è stato pubblicato (governa l'ordinamento «newest»).
    published_days_ago: int = 120


@dataclass(frozen=True)
class CustomerSpec:
    email: str
    full_name: str
    password: str
    phone: str
    line1: str
    city: str
    province: str
    postal_code: str
    #: Giorni fa in cui si è registrato.
    created_days_ago: int = 200


@dataclass(frozen=True)
class GuestSpec:
    email: str
    first_name: str
    last_name: str
    line1: str
    city: str
    province: str
    postal_code: str
    phone: str


@dataclass(frozen=True)
class CouponSpec:
    code: str
    kind: str
    value: int
    label: str
    min_subtotal_cents: int = 0
    max_discount_cents: int | None = None
    usage_limit: int | None = None
    per_customer_limit: int | None = 1
    starts_days_ago: int | None = None
    ends_days_ahead: int | None = None
    #: Se valorizzato, il coupon è **scaduto** da tanti giorni (serve a provare il rifiuto).
    ended_days_ago: int | None = None
    is_active: bool = True


@dataclass(frozen=True)
class ReviewSpec:
    product_slug: str
    author_email: str
    rating: int
    title: str
    body: str
    days_ago: int


# --- linee ----------------------------------------------------------------------------------

#: Il campo `brand` porta la **linea**, non il marchio: in un mono-marca ripetere «Aurelia»
#: su ogni card sarebbe rumore, mentre la linea dice subito che tipo di borsa si sta
#: guardando (strutturata, morbida, da sera, numerata).
SARTORIA = "Aurelia Sartoria"
NAPPA = "Aurelia Nappa"
SERA = "Aurelia Sera"
NUMERATA = "Aurelia Numerata"

# --- colori -----------------------------------------------------------------------------------

#: Tinte reali di pelletteria, con l'esadecimale che la vetrina usa per il pallino colore.
NERO = OptionValueSpec("Nero", "#1b1917")
CUOIO = OptionValueSpec("Cuoio", "#a86b3c")
MORO = OptionValueSpec("Testa di moro", "#3f2b21")
PANNA = OptionValueSpec("Panna", "#ede4d5")
BORDEAUX = OptionValueSpec("Bordeaux", "#5b2130")
CAMMELLO = OptionValueSpec("Cammello", "#c39a6b")
TORTORA = OptionValueSpec("Tortora", "#a1978c")
BOSCO = OptionValueSpec("Verde bosco", "#2e3f31")
BLU_NOTTE = OptionValueSpec("Blu notte", "#222c42")
CIPRIA = OptionValueSpec("Cipria", "#dcbcb4")
AVORIO = OptionValueSpec("Avorio", "#f0e8da")
TERRACOTTA = OptionValueSpec("Terracotta", "#a2542f")
TELA_NATURALE = OptionValueSpec("Tela naturale", "#d9cdb4")


def _colori(*values: OptionValueSpec) -> OptionSpec:
    return OptionSpec(name="Colore", values=values)


def _misure(*values: str) -> OptionSpec:
    return OptionSpec(name="Dimensione", values=tuple(OptionValueSpec(v) for v in values))


# --- categorie ------------------------------------------------------------------------------

CATEGORIES: tuple[CategorySpec, ...] = (
    CategorySpec(
        slug="a-mano",
        name="A mano",
        description=(
            "Bauletti e borse con manico corto, fondo rigido e struttura interna: stanno in "
            "piedi da sole e tengono la forma per anni. Tutte con tracolla rimovibile, così "
            "diventano borse da giornata quando serve."
        ),
        position=1,
    ),
    CategorySpec(
        slug="a-spalla",
        name="A spalla",
        description=(
            "Spalline larghe e cadute misurate per passare sopra un cappotto. Forme morbide "
            "che si appiattiscono sotto il braccio: quelle che si portano davvero tutto il giorno."
        ),
        position=2,
    ),
    CategorySpec(
        slug="tracolla",
        name="Tracolla",
        description=(
            "Da portare di traverso, con la tracolla regolabile su dieci fori o più: dalla "
            "vita alla spalla, con o senza piumino. Il formato con cui si esce senza pensarci."
        ),
        position=3,
    ),
    CategorySpec(
        slug="tote",
        name="Tote",
        description=(
            "Capienza misurata su cose vere: portatile, cartelline A4 in piedi, una bottiglia. "
            "Fondi doppiati e piedini metallici, perché è lì che una tote si consuma per prima."
        ),
        position=4,
    ),
    CategorySpec(
        slug="clutch",
        name="Clutch",
        description=(
            "Pochette e buste da sera, con catenella rimovibile dove ha senso. Fodere in raso, "
            "chiusure che si aprono con due dita e spessori che entrano dentro una tote."
        ),
        position=5,
    ),
    CategorySpec(
        slug="mini",
        name="Mini",
        description=(
            "Piccole ma progettate: bocca larga per trovare le cose alla prima occhiata e "
            "struttura che non si accartoccia. Telefono, carte, chiavi e un astuccio."
        ),
        position=6,
    ),
)


# --- prodotti -------------------------------------------------------------------------------

PRODUCTS: tuple[ProductSpec, ...] = (
    # ---------------------------------------------------------------------- A mano
    ProductSpec(
        slug="borsa-a-mano-ortensia",
        name="Ortensia",
        subtitle="Bauletto strutturato in vitello saffiano, montato a mano",
        description=(
            "Il saffiano è un vitello stampato e rifinito a caldo: resiste ai graffi e non "
            "prende la forma della spalla, quindi la borsa è la stessa dopo tre anni di uso "
            "quotidiano. Il fondo ha base rigida e quattro piedini in metallo, così sta in "
            "piedi anche vuota su una scrivania. Con la maniglia si porta a mano, con la "
            "tracolla inclusa diventa una borsa da ufficio."
        ),
        brand=SARTORIA,
        category_slug="a-mano",
        attributes={
            "Pelle": "Vitello saffiano, concia al cromo esente da metalli pesanti",
            "Ferramenta": "Ottone galvanizzato palladio",
            "Dimensioni": "Piccola 24 × 18 × 11 cm · Media 30 × 22 × 13 cm",
            "Peso": "780 g (Piccola) — 960 g (Media)",
            "Chiusura": "Girello a scatto sotto la patta",
            "Interni": "Fodera in tela di cotone, tasca con zip e due tasche piatte",
            "Tracolla": "Rimovibile, regolabile 108–124 cm",
            "Lavorazione": "Taglio e cucitura a Scandicci (FI)",
        },
        images=4,
        is_featured=True,
        popularity=9,
        published_days_ago=210,
        options=(_colori(NERO, CUOIO, BORDEAUX), _misure("Piccola", "Media")),
        variants=(
            VariantSpec("AUR-ORT-NER-P", ("Nero", "Piccola"), 78000, None, 12, 780, image_index=1),
            VariantSpec("AUR-ORT-NER-M", ("Nero", "Media"), 89000, None, 8, 960, image_index=1),
            VariantSpec("AUR-ORT-CUO-P", ("Cuoio", "Piccola"), 78000, 89000, 5, 780, image_index=2),
            VariantSpec("AUR-ORT-CUO-M", ("Cuoio", "Media"), 89000, None, 3, 960, image_index=2),
            VariantSpec("AUR-ORT-BOR-P", ("Bordeaux", "Piccola"), 78000, None, 0, 780, image_index=3),
            VariantSpec("AUR-ORT-BOR-M", ("Bordeaux", "Media"), 89000, 99000, 6, 960, image_index=3),
        ),
    ),
    ProductSpec(
        slug="borsa-a-mano-livia",
        name="Livia",
        subtitle="Due manici corti e fondo rigido: sta in piedi da sola",
        description=(
            "Vitello pieno fiore con la grana naturale lasciata a vista: le prime pieghe "
            "compaiono dopo qualche mese e poi restano quelle. I manici sono rivestiti a mano "
            "e cuciti con filo di lino cerato, il punto che si consuma per ultimo. Dentro "
            "entrano un portafoglio grande, un astuccio e una bottiglietta da mezzo litro in piedi."
        ),
        brand=SARTORIA,
        category_slug="a-mano",
        attributes={
            "Pelle": "Vitello pieno fiore, concia al vegetale a Santa Croce sull'Arno (PI)",
            "Ferramenta": "Ottone spazzolato oro chiaro",
            "Dimensioni": "28 × 21 × 14 cm",
            "Peso": "890 g",
            "Chiusura": "Cerniera centrale con doppio cursore",
            "Interni": "Fodera in twill di cotone, tasca con zip e portacellulare",
            "Tracolla": "Rimovibile, regolabile 100–118 cm",
            "Lavorazione": "Cucita a mano a Tolentino (MC)",
        },
        images=4,
        is_featured=True,
        popularity=8,
        published_days_ago=195,
        options=(_colori(MORO, NERO, CAMMELLO),),
        variants=(
            VariantSpec("AUR-LIV-MOR", ("Testa di moro",), 74000, None, 9, 890, image_index=1),
            VariantSpec("AUR-LIV-NER", ("Nero",), 74000, None, 14, 890, image_index=2),
            VariantSpec("AUR-LIV-CAM", ("Cammello",), 74000, 82000, 2, 890, image_index=3),
        ),
    ),
    ProductSpec(
        slug="borsa-a-mano-bice",
        name="Bice",
        subtitle="Trapezio con patta e chiusura a leva in ottone",
        description=(
            "La patta copre tutta la bocca della borsa e si apre con una leva sola, anche con "
            "l'altra mano occupata. Il vitello è rifinito a spazzola, una finitura che assorbe "
            "i piccoli segni invece di mostrarli. Formato compatto ma profondo: ci sta una "
            "giornata fuori, non il computer."
        ),
        brand=SARTORIA,
        category_slug="a-mano",
        attributes={
            "Pelle": "Vitello spazzolato",
            "Ferramenta": "Ottone anticato",
            "Dimensioni": "26 × 19 × 12 cm",
            "Peso": "740 g",
            "Chiusura": "Leva girevole sotto la patta",
            "Interni": "Fodera in microfibra, tasca piatta",
            "Tracolla": "Rimovibile, regolabile 102–120 cm",
            "Lavorazione": "Taglio e cucitura a Scandicci (FI)",
        },
        popularity=6,
        published_days_ago=168,
        options=(_colori(CUOIO, NERO, BOSCO),),
        variants=(
            VariantSpec("AUR-BIC-CUO", ("Cuoio",), 62000, None, 16, 740, image_index=1),
            VariantSpec("AUR-BIC-NER", ("Nero",), 62000, None, 11, 740, image_index=2),
            VariantSpec("AUR-BIC-BOS", ("Verde bosco",), 62000, 69000, 4, 740, image_index=3),
        ),
    ),
    ProductSpec(
        slug="borsa-a-mano-delia",
        name="Delia",
        subtitle="Nappa morbida senza struttura: si adatta a quello che contiene",
        description=(
            "Nappa di agnello senza rinforzi interni: la borsa cade, si adatta al contenuto e "
            "appoggiata su un tavolo si rilassa. Le cuciture sono ribattute a filo doppio, "
            "l'unico modo di tenere insieme una pelle da otto decimi. Di giorno con il "
            "cappotto o la sera con un abito, funziona uguale."
        ),
        brand=NAPPA,
        category_slug="a-mano",
        attributes={
            "Pelle": "Nappa di agnello 0,8 mm",
            "Ferramenta": "Ottone galvanizzato palladio",
            "Dimensioni": "29 × 20 × 9 cm",
            "Peso": "540 g",
            "Chiusura": "Coulisse in cordoncino di pelle e bottone magnetico",
            "Interni": "Fodera in cotone, tasca con zip",
            "Tracolla": "Non prevista: doppio manico morbido, caduta 14 cm",
            "Lavorazione": "Cucita a Vigevano (PV)",
        },
        popularity=5,
        published_days_ago=150,
        options=(_colori(PANNA, BORDEAUX, NERO),),
        variants=(
            VariantSpec("AUR-DEL-PAN", ("Panna",), 54000, None, 7, 540, image_index=1),
            VariantSpec("AUR-DEL-BOR", ("Bordeaux",), 54000, None, 13, 540, image_index=2),
            VariantSpec("AUR-DEL-NER", ("Nero",), 54000, 59000, 21, 540, image_index=3),
        ),
    ),
    ProductSpec(
        slug="borsa-a-mano-regina",
        name="Regina",
        subtitle="Sessanta esemplari numerati, vitello lucidato a mano",
        description=(
            "Il vitello box viene lucidato a mano con cera d'api passata in tre tempi: la "
            "superficie prende una profondità che nessuna finitura a spruzzo ottiene. Ogni "
            "pezzo è numerato a caldo sul retro della patta e arriva con il nome di chi l'ha "
            "cucito. Sessanta esemplari, poi la forma esce dal catalogo e non rientra."
        ),
        brand=NUMERATA,
        category_slug="a-mano",
        attributes={
            "Pelle": "Vitello box lucidato a mano con cera d'api",
            "Ferramenta": "Ottone massiccio placcato oro 18 kt",
            "Dimensioni": "27 × 20 × 13 cm",
            "Peso": "1.020 g",
            "Chiusura": "Girello con lucchetto e due chiavi",
            "Interni": "Fodera in capretto, tasca con zip",
            "Tracolla": "Rimovibile, regolabile 98–112 cm",
            "Edizione": "60 esemplari numerati, cucitura a mano a Tolentino (MC)",
        },
        images=4,
        popularity=2,
        published_days_ago=18,
        options=(_colori(NERO, BORDEAUX),),
        variants=(
            VariantSpec("AUR-REG-NER", ("Nero",), 248000, None, 1, 1020, 1, image_index=1),
            VariantSpec("AUR-REG-BOR", ("Bordeaux",), 248000, None, 0, 1020, 1, image_index=2),
        ),
    ),
    # -------------------------------------------------------------------- A spalla
    ProductSpec(
        slug="borsa-a-spalla-sabina",
        name="Sabina",
        subtitle="Hobo in nappa lavata: una spalla, mezza giornata fuori",
        description=(
            "Una sola cucitura sul fondo e nessun rinforzo: la nappa si raccoglie sotto il "
            "braccio e la borsa resta piatta quando è vuota. La spallina è larga quattro "
            "centimetri, che è la differenza fra portarla due ore e portarla tutto il giorno. "
            "Capienza reale: cartellina A4, ombrello pieghevole, portafoglio."
        ),
        brand=NAPPA,
        category_slug="a-spalla",
        attributes={
            "Pelle": "Nappa di vitello lavata",
            "Ferramenta": "Ottone spazzolato oro chiaro",
            "Dimensioni": "38 × 28 × 12 cm",
            "Peso": "620 g",
            "Chiusura": "Cerniera con cursore in pelle",
            "Interni": "Fodera in twill, tasca con zip e due portacellulare",
            "Tracolla": "Spallina fissa larga 4 cm, caduta 24 cm",
            "Lavorazione": "Taglio e cucitura a Scandicci (FI)",
        },
        images=4,
        is_featured=True,
        popularity=9,
        published_days_ago=205,
        options=(_colori(CAMMELLO, NERO, TORTORA),),
        variants=(
            VariantSpec("AUR-SAB-CAM", ("Cammello",), 69000, None, 18, 620, image_index=1),
            VariantSpec("AUR-SAB-NER", ("Nero",), 69000, None, 24, 620, image_index=2),
            VariantSpec("AUR-SAB-TOR", ("Tortora",), 69000, 76000, 0, 620, image_index=3),
        ),
    ),
    ProductSpec(
        slug="borsa-a-spalla-emilia",
        name="Emilia",
        subtitle="Baguette in vitello con manico corto, sotto il braccio",
        description=(
            "Forma allungata e manico corto: la borsa resta ferma sotto il braccio anche in "
            "metropolitana. Il vitello è stampato a grana fine e rifinito con un tampone "
            "d'olio, quindi i segni si spengono passandoci un dito. Tiene telefono grande, "
            "portachiavi e un rossetto: il resto no, ed è voluto."
        ),
        brand=SARTORIA,
        category_slug="a-spalla",
        attributes={
            "Pelle": "Vitello grana fine rifinito a olio",
            "Ferramenta": "Ottone galvanizzato palladio",
            "Dimensioni": "27 × 14 × 7 cm",
            "Peso": "460 g",
            "Chiusura": "Cerniera superiore",
            "Interni": "Fodera in cotone, tasca piatta",
            "Tracolla": "Manico corto fisso, caduta 16 cm",
            "Lavorazione": "Cucita a Scandicci (FI)",
        },
        popularity=7,
        published_days_ago=140,
        options=(_colori(BORDEAUX, NERO, CUOIO),),
        variants=(
            VariantSpec("AUR-EMI-BOR", ("Bordeaux",), 58000, None, 15, 460, image_index=1),
            VariantSpec("AUR-EMI-NER", ("Nero",), 58000, None, 3, 460, image_index=2),
            VariantSpec("AUR-EMI-CUO", ("Cuoio",), 58000, 64000, 9, 460, image_index=3),
        ),
    ),
    ProductSpec(
        slug="borsa-a-spalla-adele",
        name="Adele",
        subtitle="Catena piatta in ottone, a spalla o accorciata a mano",
        description=(
            "La catena è piatta e intrecciata con una striscia di pelle: non si impiglia nei "
            "capelli e non tira sul cappotto. Doppiando l'anello si accorcia a manico da mano, "
            "con un gesto solo. Il vitello saffiano tiene la forma rettangolare senza cartone "
            "interno, quindi la borsa non si gonfia."
        ),
        brand=SARTORIA,
        category_slug="a-spalla",
        attributes={
            "Pelle": "Vitello saffiano",
            "Ferramenta": "Catena piatta in ottone galvanizzato oro",
            "Dimensioni": "25 × 16 × 8 cm",
            "Peso": "700 g",
            "Chiusura": "Patta con clip magnetica",
            "Interni": "Fodera in capretto, tasca portacarte",
            "Tracolla": "Catena regolabile: 55 cm a mano o 110 cm a tracolla",
            "Lavorazione": "Cucita a Tolentino (MC)",
        },
        popularity=6,
        published_days_ago=128,
        options=(_colori(NERO, PANNA),),
        variants=(
            VariantSpec("AUR-ADE-NER", ("Nero",), 76000, None, 10, 700, image_index=1),
            VariantSpec("AUR-ADE-PAN", ("Panna",), 76000, 84000, 3, 700, image_index=2),
        ),
    ),
    ProductSpec(
        slug="borsa-a-spalla-corinna",
        name="Corinna",
        subtitle="Camoscio spazzolato, nessuna struttura interna",
        description=(
            "Camoscio di vitello spazzolato a mano, pelo corto e uniforme, che si ravviva con "
            "la gomma inclusa. Non ha rinforzi: si appiattisce sotto il braccio e riprende la "
            "forma appena la si riempie. Va trattata con lo spray idrorepellente prima del "
            "primo uso, poi due volte l'anno."
        ),
        brand=NAPPA,
        category_slug="a-spalla",
        attributes={
            "Pelle": "Camoscio di vitello spazzolato",
            "Ferramenta": "Ottone anticato",
            "Dimensioni": "34 × 26 × 10 cm",
            "Peso": "580 g",
            "Chiusura": "Bottone magnetico",
            "Interni": "Fodera in cotone, tasca con zip",
            "Tracolla": "Spallina fissa, caduta 26 cm",
            "Cura": "Spray idrorepellente e gomma per camoscio inclusi",
        },
        popularity=5,
        published_days_ago=60,
        options=(_colori(TERRACOTTA, BLU_NOTTE, TORTORA),),
        variants=(
            VariantSpec("AUR-COR-TER", ("Terracotta",), 64000, None, 12, 580, image_index=1),
            VariantSpec("AUR-COR-BLU", ("Blu notte",), 64000, None, 2, 580, image_index=2),
            VariantSpec("AUR-COR-TOR", ("Tortora",), 64000, 71000, 8, 580, image_index=3),
        ),
    ),
    ProductSpec(
        slug="borsa-a-spalla-nora",
        name="Nora",
        subtitle="Piatta e rigida: tiene un tablet da 11 pollici",
        description=(
            "Sei centimetri di profondità e fondo irrigidito: la borsa resta piatta contro il "
            "fianco e non si gonfia mai. Dentro c'è uno scomparto imbottito che prende un "
            "tablet da 11 pollici o un quaderno A5. Il vitello è rifinito opaco, la finitura "
            "che invecchia meglio sugli spigoli."
        ),
        brand=SARTORIA,
        category_slug="a-spalla",
        attributes={
            "Pelle": "Vitello rifinito opaco",
            "Ferramenta": "Ottone galvanizzato palladio",
            "Dimensioni": "32 × 24 × 6 cm",
            "Peso": "650 g",
            "Chiusura": "Cerniera perimetrale su tre lati",
            "Interni": "Scomparto imbottito per tablet, due tasche piatte",
            "Tracolla": "Rimovibile, regolabile 100–116 cm",
            "Lavorazione": "Taglio e cucitura a Scandicci (FI)",
        },
        popularity=4,
        published_days_ago=118,
        options=(_colori(NERO, MORO),),
        variants=(
            VariantSpec("AUR-NOR-NER", ("Nero",), 52000, None, 20, 650, image_index=1),
            VariantSpec("AUR-NOR-MOR", ("Testa di moro",), 52000, None, 14, 650, image_index=2),
        ),
    ),
    # -------------------------------------------------------------------- Tracolla
    ProductSpec(
        slug="tracolla-vera",
        name="Vera",
        subtitle="Tre soffietti: si apre come un libro",
        description=(
            "Tre scomparti a soffietto che si aprono tutti insieme: si vede cosa c'è dentro "
            "senza frugare, ed è la ragione per cui la maggior parte delle clienti la "
            "riordina in un secondo colore. Il saffiano tiene la forma anche vuota, quindi non "
            "si accartoccia appesa a un gancio. La tracolla ha undici fori di regolazione."
        ),
        brand=SARTORIA,
        category_slug="tracolla",
        attributes={
            "Pelle": "Vitello saffiano",
            "Ferramenta": "Ottone galvanizzato palladio",
            "Dimensioni": "22 × 16 × 8 cm",
            "Peso": "480 g",
            "Chiusura": "Patta con girello",
            "Interni": "Tre scomparti a soffietto, tasca portacarte",
            "Tracolla": "Rimovibile, regolabile 96–124 cm su undici fori",
            "Lavorazione": "Cucita a Scandicci (FI)",
        },
        images=4,
        is_featured=True,
        popularity=9,
        published_days_ago=185,
        options=(_colori(NERO, CUOIO, CIPRIA),),
        variants=(
            VariantSpec("AUR-VER-NER", ("Nero",), 44000, None, 26, 480, image_index=1),
            VariantSpec("AUR-VER-CUO", ("Cuoio",), 44000, None, 17, 480, image_index=2),
            VariantSpec("AUR-VER-CIP", ("Cipria",), 44000, 49000, 6, 480, image_index=3),
        ),
    ),
    ProductSpec(
        slug="tracolla-alma",
        name="Alma",
        subtitle="Tre scomparti separati, niente da frugare",
        description=(
            "Ogni scomparto ha la sua apertura: telefono da un lato, carte dall'altro, il "
            "resto in mezzo. La pelle è un vitello a grana media che sopporta la borsa "
            "appoggiata per terra senza segnarsi. Vuota pesa 490 grammi, misurati con la "
            "tracolla montata."
        ),
        brand=SARTORIA,
        category_slug="tracolla",
        attributes={
            "Pelle": "Vitello grana media",
            "Ferramenta": "Ottone anticato",
            "Dimensioni": "24 × 17 × 9 cm",
            "Peso": "490 g",
            "Chiusura": "Due cerniere e una patta magnetica",
            "Interni": "Tre scomparti indipendenti, tasca con zip",
            "Tracolla": "Rimovibile, regolabile 98–122 cm",
            "Lavorazione": "Cucita a Vigevano (PV)",
        },
        popularity=6,
        published_days_ago=68,
        options=(_colori(NERO, BOSCO),),
        variants=(
            VariantSpec("AUR-ALM-NER", ("Nero",), 49000, None, 19, 490, image_index=1),
            VariantSpec("AUR-ALM-BOS", ("Verde bosco",), 49000, None, 5, 490, image_index=2),
        ),
    ),
    ProductSpec(
        slug="tracolla-nina",
        name="Nina",
        subtitle="Micro tracolla: telefono, carte, chiavi",
        description=(
            "Ventidue centimetri che tengono esattamente un telefono da 6,7 pollici con la "
            "cover, tre carte e le chiavi di casa. La nappa è morbida ma il retro è accoppiato "
            "a un tessuto tecnico, così non si deforma con il telefono dentro. È il pezzo con "
            "cui si prova il marchio la prima volta."
        ),
        brand=NAPPA,
        category_slug="tracolla",
        attributes={
            "Pelle": "Nappa di vitello con retro accoppiato",
            "Ferramenta": "Ottone galvanizzato palladio",
            "Dimensioni": "22 × 13 × 5 cm",
            "Peso": "310 g",
            "Chiusura": "Cerniera superiore",
            "Interni": "Fodera in cotone, tasca portacarte",
            "Tracolla": "Rimovibile, regolabile 100–120 cm",
            "Lavorazione": "Cucita a Vigevano (PV)",
        },
        popularity=8,
        published_days_ago=52,
        options=(_colori(NERO, CIPRIA, CUOIO),),
        variants=(
            VariantSpec("AUR-NIN-NER", ("Nero",), 26000, None, 38, 310, image_index=1),
            VariantSpec("AUR-NIN-CIP", ("Cipria",), 26000, None, 22, 310, image_index=2),
            VariantSpec("AUR-NIN-CUO", ("Cuoio",), 26000, 29000, 2, 310, image_index=3),
        ),
    ),
    ProductSpec(
        slug="tracolla-iride",
        name="Iride",
        subtitle="Busta in camoscio con tracolla a nastro",
        description=(
            "Una busta piatta in camoscio con la tracolla in nastro di cotone e cuoio: si "
            "porta di traverso sopra un cappotto senza appesantirlo. Il camoscio è il lato "
            "interno della pelle, più opaco e più caldo del fiore, e va spazzolato nel verso "
            "del pelo. Formato da sera che regge anche una giornata."
        ),
        brand=NAPPA,
        category_slug="tracolla",
        attributes={
            "Pelle": "Camoscio di vitello",
            "Ferramenta": "Ottone spazzolato oro chiaro",
            "Dimensioni": "26 × 17 × 4 cm",
            "Peso": "360 g",
            "Chiusura": "Patta con bottone magnetico",
            "Interni": "Fodera in raso di cotone, tasca piatta",
            "Tracolla": "Nastro di cotone e cuoio, regolabile 92–116 cm",
            "Cura": "Spazzola per camoscio inclusa",
        },
        popularity=5,
        published_days_ago=45,
        options=(_colori(TORTORA, BORDEAUX),),
        variants=(
            VariantSpec("AUR-IRI-TOR", ("Tortora",), 38000, None, 16, 360, image_index=1),
            VariantSpec("AUR-IRI-BOR", ("Bordeaux",), 38000, None, 9, 360, image_index=2),
        ),
    ),
    ProductSpec(
        slug="tracolla-anita",
        name="Anita",
        subtitle="Secchiello con coulisse in cordoncino di pelle",
        description=(
            "Il secchiello si chiude con un cordoncino di pelle intrecciata che passa in otto "
            "occhielli metallici: si stringe con un gesto e resta chiuso. Dentro c'è un sacco "
            "rimovibile, così la borsa si svuota senza rovesciarla sul letto. La nappa lavata "
            "è morbida dal primo giorno, senza rodaggio."
        ),
        brand=NAPPA,
        category_slug="tracolla",
        attributes={
            "Pelle": "Nappa di vitello lavata",
            "Ferramenta": "Occhielli e moschettoni in ottone anticato",
            "Dimensioni": "24 × 26 × 15 cm",
            "Peso": "520 g",
            "Chiusura": "Coulisse in cordoncino di pelle intrecciata",
            "Interni": "Sacco interno rimovibile, tasca con zip",
            "Tracolla": "Rimovibile, regolabile 104–126 cm",
            "Lavorazione": "Cucita a Scandicci (FI)",
        },
        popularity=7,
        published_days_ago=96,
        options=(_colori(CUOIO, NERO, PANNA),),
        variants=(
            VariantSpec("AUR-ANI-CUO", ("Cuoio",), 56000, None, 13, 520, image_index=1),
            VariantSpec("AUR-ANI-NER", ("Nero",), 56000, None, 11, 520, image_index=2),
            VariantSpec("AUR-ANI-PAN", ("Panna",), 56000, 62000, 1, 520, image_index=3),
        ),
    ),
    # ------------------------------------------------------------------------ Tote
    ProductSpec(
        slug="tote-camilla",
        name="Camilla",
        subtitle="Tote da lavoro: portatile da 14 pollici e cartelline A4 in piedi",
        description=(
            "Il formato nasce da due misure precise: un portatile da 14 pollici nella tasca "
            "imbottita e le cartelline A4 in piedi accanto, senza piegarle. I manici hanno "
            "27 centimetri di caduta, quindi passano sopra un cappotto invernale. Il vitello "
            "del fondo è doppiato: è il punto che cede per primo su tutte le tote."
        ),
        brand=SARTORIA,
        category_slug="tote",
        attributes={
            "Pelle": "Vitello pieno fiore, fondo doppiato",
            "Ferramenta": "Ottone galvanizzato palladio",
            "Dimensioni": "Media 36 × 28 × 14 cm · Grande 41 × 31 × 16 cm",
            "Peso": "1.010 g (Media) — 1.180 g (Grande)",
            "Chiusura": "Clip magnetica centrale",
            "Interni": "Tasca imbottita per portatile da 14 pollici, tasca con zip, due piatte",
            "Tracolla": "Tracolla lunga inclusa, regolabile 100–118 cm",
            "Lavorazione": "Taglio e cucitura a Scandicci (FI)",
        },
        images=4,
        is_featured=True,
        popularity=9,
        published_days_ago=240,
        options=(_colori(NERO, CUOIO), _misure("Media", "Grande")),
        variants=(
            VariantSpec("AUR-CAM-NER-M", ("Nero", "Media"), 89000, None, 14, 1010, image_index=1),
            VariantSpec("AUR-CAM-NER-G", ("Nero", "Grande"), 99000, None, 9, 1180, image_index=1),
            VariantSpec("AUR-CAM-CUO-M", ("Cuoio", "Media"), 89000, 99000, 6, 1010, image_index=2),
            VariantSpec("AUR-CAM-CUO-G", ("Cuoio", "Grande"), 99000, None, 0, 1180, image_index=2),
        ),
    ),
    ProductSpec(
        slug="tote-elsa",
        name="Elsa",
        subtitle="Shopper morbida che si piega in due nel bagaglio",
        description=(
            "Nessuna struttura e nessun fondo rigido: la shopper si piega in due e sta in "
            "valigia. La nappa è più spessa del solito, 1,2 mm, perché senza rinforzi è la "
            "pelle a fare tutto il lavoro. Manici lunghi: passa a spalla anche sopra un piumino."
        ),
        brand=NAPPA,
        category_slug="tote",
        attributes={
            "Pelle": "Nappa di vitello 1,2 mm",
            "Ferramenta": "Ottone spazzolato oro chiaro",
            "Dimensioni": "40 × 33 × 13 cm",
            "Peso": "720 g",
            "Chiusura": "Bottone magnetico",
            "Interni": "Fodera in cotone, tasca con zip e portacellulare",
            "Tracolla": "Manici a spalla, caduta 25 cm",
            "Lavorazione": "Cucita a Vigevano (PV)",
        },
        popularity=7,
        published_days_ago=132,
        options=(_colori(PANNA, NERO, CAMMELLO),),
        variants=(
            VariantSpec("AUR-ELS-PAN", ("Panna",), 62000, None, 15, 720, image_index=1),
            VariantSpec("AUR-ELS-NER", ("Nero",), 62000, None, 23, 720, image_index=2),
            VariantSpec("AUR-ELS-CAM", ("Cammello",), 62000, 68000, 0, 720, image_index=3),
        ),
    ),
    ProductSpec(
        slug="tote-olga",
        name="Olga",
        subtitle="Ventiquattrore con soffietto a fondo e piedini",
        description=(
            "Una ventiquattrore vera: soffietto che guadagna quattro centimetri quando serve, "
            "quattro piedini metallici e una base che non si imbarca. Il vitello è conciato al "
            "vegetale e nei primi mesi scurisce di un tono, poi si ferma. È la borsa di chi "
            "porta in giro un computer ogni giorno e vuole che si veda il meno possibile."
        ),
        brand=SARTORIA,
        category_slug="tote",
        attributes={
            "Pelle": "Vitello conciato al vegetale a Santa Croce sull'Arno (PI)",
            "Ferramenta": "Ottone anticato",
            "Dimensioni": "38 × 29 × 12–16 cm con soffietto aperto",
            "Peso": "1.240 g",
            "Chiusura": "Cerniera doppia con lucchetto",
            "Interni": "Tasca imbottita per portatile da 15 pollici, organizer a tre tasche",
            "Tracolla": "Rimovibile e imbottita, regolabile 96–114 cm",
            "Lavorazione": "Cucita a mano a Tolentino (MC)",
        },
        images=4,
        is_featured=True,
        popularity=6,
        published_days_ago=220,
        options=(_colori(MORO, NERO),),
        variants=(
            VariantSpec("AUR-OLG-MOR", ("Testa di moro",), 115000, None, 2, 1240, image_index=1),
            VariantSpec("AUR-OLG-NER", ("Nero",), 115000, 129000, 7, 1240, image_index=2),
        ),
    ),
    ProductSpec(
        slug="tote-rosa",
        name="Rosa",
        subtitle="Tela di cotone e cuoio: la borsa del sabato",
        description=(
            "Tela di cotone ritorto da 480 grammi con manici, fondo e bordi in cuoio: le parti "
            "che si consumano sono quelle in pelle, e in laboratorio si sostituiscono. La tela "
            "si lava a spugna e con gli anni si ammorbidisce come una camicia. Ci sta il "
            "mercato del sabato o un cambio per la palestra."
        ),
        brand=SARTORIA,
        category_slug="tote",
        attributes={
            "Pelle": "Cuoio conciato al vegetale su tela di cotone 480 g/m²",
            "Ferramenta": "Rivetti in ottone grezzo",
            "Dimensioni": "42 × 34 × 15 cm",
            "Peso": "580 g",
            "Chiusura": "Aperta, con laccio di chiusura in cuoio",
            "Interni": "Una tasca piatta interna, senza fodera",
            "Tracolla": "Manici in cuoio, caduta 26 cm",
            "Lavorazione": "Confezionata a Scandicci (FI)",
        },
        popularity=6,
        published_days_ago=84,
        options=(_colori(TELA_NATURALE, BLU_NOTTE),),
        variants=(
            VariantSpec("AUR-ROS-NAT", ("Tela naturale",), 29000, None, 34, 580, image_index=1),
            VariantSpec("AUR-ROS-BLU", ("Blu notte",), 29000, None, 27, 580, image_index=2),
        ),
    ),
    ProductSpec(
        slug="tote-vittoria",
        name="Vittoria",
        subtitle="Quaranta esemplari, un solo pellame per tutta la serie",
        description=(
            "Tutta la serie è tagliata da un unico lotto di pelle conciata al vegetale: "
            "quaranta borse con lo stesso tono esatto, cosa che non si ripeterà. Fondo e "
            "manici sono cuciti a mano con filo di lino, otto punti al centimetro. Arriva con "
            "la scheda del lotto e il numero inciso sul cursore della cerniera."
        ),
        brand=NUMERATA,
        category_slug="tote",
        attributes={
            "Pelle": "Vitello conciato al vegetale, lotto unico",
            "Ferramenta": "Ottone massiccio non trattato, si patina con l'uso",
            "Dimensioni": "39 × 30 × 15 cm",
            "Peso": "1.300 g",
            "Chiusura": "Cerniera con cursore inciso",
            "Interni": "Fodera in lino, tasca con zip e portapenne",
            "Tracolla": "Rimovibile, regolabile 98–116 cm",
            "Edizione": "40 esemplari numerati, cucitura a mano a Tolentino (MC)",
        },
        images=4,
        popularity=2,
        published_days_ago=26,
        options=(_colori(CUOIO, MORO),),
        variants=(
            VariantSpec("AUR-VIT-CUO", ("Cuoio",), 219000, None, 2, 1300, 1, image_index=1),
            VariantSpec("AUR-VIT-MOR", ("Testa di moro",), 219000, None, 0, 1300, 1, image_index=2),
        ),
    ),
    # ---------------------------------------------------------------------- Clutch
    ProductSpec(
        slug="clutch-serena",
        name="Serena",
        subtitle="Nappa plissettata a mano, chiusura a bacio",
        description=(
            "La plissettatura è fatta a mano, piega per piega su nappa di agnello, e poi "
            "fissata a caldo: resta ferma anche dopo una stagione di borse impilate. La "
            "chiusura a bacio si apre con due dita e lo scatto si sente. Ci stanno telefono, "
            "carte e un rossetto, che è quello che serve la sera."
        ),
        brand=SERA,
        category_slug="clutch",
        attributes={
            "Pelle": "Nappa di agnello plissettata a mano",
            "Ferramenta": "Chiusura a bacio in ottone galvanizzato oro",
            "Dimensioni": "24 × 14 × 5 cm",
            "Peso": "330 g",
            "Chiusura": "A bacio, con scatto",
            "Interni": "Fodera in raso di seta, tasca piatta",
            "Tracolla": "Catenella rimovibile da 110 cm inclusa",
            "Lavorazione": "Plissé e cucitura a Scandicci (FI)",
        },
        is_featured=True,
        popularity=8,
        published_days_ago=160,
        options=(_colori(BORDEAUX, NERO, CIPRIA),),
        variants=(
            VariantSpec("AUR-SER-BOR", ("Bordeaux",), 34000, None, 18, 330, image_index=1),
            VariantSpec("AUR-SER-NER", ("Nero",), 34000, None, 25, 330, image_index=2),
            VariantSpec("AUR-SER-CIP", ("Cipria",), 34000, 38000, 4, 330, image_index=3),
        ),
    ),
    ProductSpec(
        slug="clutch-ida",
        name="Ida",
        subtitle="Busta piatta in saffiano, sta dentro una tote",
        description=(
            "Spessa due centimetri: entra in una tote come una cartella e diventa la borsa "
            "della sera quando si esce dall'ufficio. Il saffiano non si segna nemmeno tenuto "
            "in borsa insieme alle chiavi. La tasca portacarte esterna si usa più di quanto "
            "sembri: è dove finisce il badge."
        ),
        brand=SARTORIA,
        category_slug="clutch",
        attributes={
            "Pelle": "Vitello saffiano",
            "Ferramenta": "Cerniera in ottone galvanizzato palladio",
            "Dimensioni": "26 × 16 × 2 cm",
            "Peso": "230 g",
            "Chiusura": "Cerniera perimetrale",
            "Interni": "Fodera in cotone, due tasche piatte",
            "Tracolla": "Non prevista: laccio da polso incluso",
            "Lavorazione": "Cucita a Vigevano (PV)",
        },
        popularity=7,
        published_days_ago=76,
        options=(_colori(NERO, CUOIO, PANNA),),
        variants=(
            VariantSpec("AUR-IDA-NER", ("Nero",), 24000, None, 41, 230, image_index=1),
            VariantSpec("AUR-IDA-CUO", ("Cuoio",), 24000, None, 29, 230, image_index=2),
            VariantSpec("AUR-IDA-PAN", ("Panna",), 24000, 27000, 3, 230, image_index=3),
        ),
    ),
    ProductSpec(
        slug="clutch-perla",
        name="Perla",
        subtitle="Minaudière rigida con chiusura gioiello",
        description=(
            "Struttura rigida rivestita in capretto, con il fermaglio smaltato montato a mano "
            "da un orafo: non ha gioco e si chiude con un clic netto. Non si deforma se la si "
            "appoggia e vuota pesa meno di trecento grammi. Si porta in mano o con la "
            "catenella corta, più come un accessorio che come una borsa."
        ),
        brand=SERA,
        category_slug="clutch",
        attributes={
            "Pelle": "Capretto su struttura rigida",
            "Ferramenta": "Fermaglio in ottone smaltato, montato a mano",
            "Dimensioni": "20 × 11 × 6 cm",
            "Peso": "290 g",
            "Chiusura": "Fermaglio a scatto",
            "Interni": "Fodera in raso di seta, tasca a specchio",
            "Tracolla": "Catenella corta da 45 cm, rimovibile",
            "Lavorazione": "Struttura e rivestimento a Firenze",
        },
        popularity=4,
        published_days_ago=108,
        options=(_colori(NERO, AVORIO),),
        variants=(
            VariantSpec("AUR-PER-NER", ("Nero",), 89000, None, 4, 290, image_index=1),
            VariantSpec("AUR-PER-AVO", ("Avorio",), 89000, None, 0, 290, image_index=2),
        ),
    ),
    ProductSpec(
        slug="clutch-cleo",
        name="Cleo",
        subtitle="Con catena rimovibile: pochette o tracolla da sera",
        description=(
            "Togliendo la catena resta una pochette pulita da tenere in mano; rimettendola "
            "diventa una tracolla lunga. Il vitello è lucido, l'unica finitura che sotto la "
            "luce artificiale non sembra piatta. Dentro entra un telefono grande, in piedi."
        ),
        brand=SERA,
        category_slug="clutch",
        attributes={
            "Pelle": "Vitello lucido",
            "Ferramenta": "Catena in ottone galvanizzato oro",
            "Dimensioni": "23 × 13 × 6 cm",
            "Peso": "380 g",
            "Chiusura": "Patta con clip",
            "Interni": "Fodera in capretto, tasca portacarte",
            "Tracolla": "Catena rimovibile da 118 cm",
            "Lavorazione": "Cucita a Scandicci (FI)",
        },
        popularity=6,
        published_days_ago=38,
        options=(_colori(NERO, BORDEAUX, AVORIO),),
        variants=(
            VariantSpec("AUR-CLE-NER", ("Nero",), 41000, None, 21, 380, image_index=1),
            VariantSpec("AUR-CLE-BOR", ("Bordeaux",), 41000, None, 12, 380, image_index=2),
            VariantSpec("AUR-CLE-AVO", ("Avorio",), 41000, 46000, 3, 380, image_index=3),
        ),
    ),
    # ------------------------------------------------------------------------ Mini
    ProductSpec(
        slug="mini-mimosa",
        name="Mimosa",
        subtitle="Mini a mano con manico rigido in ottone rivestito",
        description=(
            "Il manico è un tondino di ottone rivestito in pelle: resta aperto, non cade sul "
            "dorso della borsa e si prende al volo. Formato mini ma con il fondo largo, quindi "
            "sta in piedi sul tavolo di un ristorante. Nappa di agnello su una struttura "
            "leggera, per non superare i 350 grammi."
        ),
        brand=SERA,
        category_slug="mini",
        attributes={
            "Pelle": "Nappa di agnello su struttura leggera",
            "Ferramenta": "Manico in ottone rivestito in pelle",
            "Dimensioni": "18 × 12 × 8 cm",
            "Peso": "340 g",
            "Chiusura": "Patta con clip magnetica",
            "Interni": "Fodera in raso di cotone, tasca piatta",
            "Tracolla": "Catenella da 105 cm inclusa e rimovibile",
            "Lavorazione": "Cucita a Scandicci (FI)",
        },
        popularity=6,
        published_days_ago=122,
        options=(_colori(CIPRIA, NERO),),
        variants=(
            VariantSpec("AUR-MIM-CIP", ("Cipria",), 39000, None, 14, 340, image_index=1),
            VariantSpec("AUR-MIM-NER", ("Nero",), 39000, 43000, 8, 340, image_index=2),
        ),
    ),
    ProductSpec(
        slug="mini-stella",
        name="Stella",
        subtitle="Mini a spalla con catena corta, sotto l'ascella",
        description=(
            "Catena corta e forma a mezzaluna: la borsa sta ferma sotto l'ascella e non balla "
            "camminando. Il vitello è trapuntato a losanghe con un'imbottitura leggera, una "
            "lavorazione che nasconde i segni d'uso invece di esibirli. Piccola ma con la bocca "
            "larga: si trova quello che c'è dentro alla prima occhiata."
        ),
        brand=SERA,
        category_slug="mini",
        attributes={
            "Pelle": "Vitello trapuntato a losanghe",
            "Ferramenta": "Catena in ottone galvanizzato oro",
            "Dimensioni": "20 × 13 × 7 cm",
            "Peso": "410 g",
            "Chiusura": "Girello sotto la patta",
            "Interni": "Fodera in capretto, tasca portacarte",
            "Tracolla": "Catena regolabile: 42 cm a spalla o 84 cm a tracolla",
            "Lavorazione": "Trapuntatura e cucitura a Scandicci (FI)",
        },
        images=4,
        is_featured=True,
        popularity=8,
        published_days_ago=100,
        options=(_colori(NERO, BORDEAUX, AVORIO),),
        variants=(
            VariantSpec("AUR-STE-NER", ("Nero",), 45000, None, 19, 410, image_index=1),
            VariantSpec("AUR-STE-BOR", ("Bordeaux",), 45000, None, 7, 410, image_index=2),
            VariantSpec("AUR-STE-AVO", ("Avorio",), 45000, 50000, 2, 410, image_index=3),
        ),
    ),
    ProductSpec(
        slug="mini-fiammetta",
        name="Fiammetta",
        subtitle="Mini bauletto in saffiano, struttura piena",
        description=(
            "Un bauletto in miniatura con la stessa costruzione di quelli grandi: fondo rigido, "
            "quattro piedini e la doppia maniglia. Il saffiano regge la forma per anni, anche "
            "tenuto in un armadio pieno. Ci stanno telefono, carte, chiavi e un astuccio piccolo."
        ),
        brand=SARTORIA,
        category_slug="mini",
        attributes={
            "Pelle": "Vitello saffiano",
            "Ferramenta": "Ottone galvanizzato palladio",
            "Dimensioni": "19 × 15 × 10 cm",
            "Peso": "450 g",
            "Chiusura": "Cerniera con lucchetto e due chiavi",
            "Interni": "Fodera in cotone, tasca piatta",
            "Tracolla": "Rimovibile, regolabile 100–120 cm",
            "Lavorazione": "Cucita a Scandicci (FI)",
        },
        popularity=5,
        published_days_ago=112,
        options=(_colori(NERO, CUOIO, BOSCO),),
        variants=(
            VariantSpec("AUR-FIA-NER", ("Nero",), 42000, None, 17, 450, image_index=1),
            VariantSpec("AUR-FIA-CUO", ("Cuoio",), 42000, None, 10, 450, image_index=2),
            VariantSpec("AUR-FIA-BOS", ("Verde bosco",), 42000, 47000, 1, 450, image_index=3),
        ),
    ),
    ProductSpec(
        slug="mini-gemma",
        name="Gemma",
        subtitle="Mini tracolla con fermaglio smaltato a fuoco",
        description=(
            "Il fermaglio è smaltato a fuoco e lucidato a mano: è l'unico elemento decorativo "
            "e per questo il resto della borsa è volutamente pulito. La pelle è un capretto "
            "sottile con retro accoppiato, morbido ma stabile. Nasce da sera, ma le clienti la "
            "portano anche di giorno con i jeans."
        ),
        brand=SERA,
        category_slug="mini",
        attributes={
            "Pelle": "Capretto con retro accoppiato",
            "Ferramenta": "Fermaglio smaltato a fuoco su ottone galvanizzato oro",
            "Dimensioni": "21 × 14 × 6 cm",
            "Peso": "390 g",
            "Chiusura": "Fermaglio a incastro",
            "Interni": "Fodera in raso di seta, tasca portacarte",
            "Tracolla": "Rimovibile, regolabile 98–118 cm",
            "Lavorazione": "Cucita a Firenze",
        },
        popularity=5,
        published_days_ago=30,
        options=(_colori(NERO, BORDEAUX),),
        variants=(
            VariantSpec("AUR-GEM-NER", ("Nero",), 52000, None, 9, 390, image_index=1),
            VariantSpec("AUR-GEM-BOR", ("Bordeaux",), 52000, None, 1, 390, image_index=2),
        ),
    ),
)


# --- clienti --------------------------------------------------------------------------------

#: Clienti finti con nomi italiani. La password è la stessa del cliente demo:
#: serve solo a poter entrare da qualunque profilo durante la dimostrazione.
_DEMO_PASSWORD = settings.DEMO_CUSTOMER_PASSWORD

CUSTOMERS: tuple[CustomerSpec, ...] = (
    CustomerSpec(
        email="giulia.ferrari@example.it",
        full_name="Giulia Ferrari",
        password=_DEMO_PASSWORD,
        phone="+39 340 118 4472",
        line1="Via Solari 24",
        city="Milano",
        province="MI",
        postal_code="20144",
        created_days_ago=310,
    ),
    CustomerSpec(
        email="marco.bianchi@example.it",
        full_name="Marco Bianchi",
        password=_DEMO_PASSWORD,
        phone="+39 335 902 1180",
        line1="Corso Vittorio Emanuele II 88",
        city="Torino",
        province="TO",
        postal_code="10121",
        created_days_ago=268,
    ),
    CustomerSpec(
        email="elena.conti@example.it",
        full_name="Elena Conti",
        password=_DEMO_PASSWORD,
        phone="+39 348 771 3306",
        line1="Via Mascarella 61",
        city="Bologna",
        province="BO",
        postal_code="40126",
        created_days_ago=205,
    ),
    CustomerSpec(
        email="davide.ricci@example.it",
        full_name="Davide Ricci",
        password=_DEMO_PASSWORD,
        phone="+39 331 445 2091",
        line1="Via dei Serpenti 12",
        city="Roma",
        province="RM",
        postal_code="00184",
        created_days_ago=164,
    ),
    CustomerSpec(
        email="sara.lombardi@example.it",
        full_name="Sara Lombardi",
        password=_DEMO_PASSWORD,
        phone="+39 349 220 8834",
        line1="Via del Moro 7",
        city="Firenze",
        province="FI",
        postal_code="50123",
        created_days_ago=121,
    ),
    CustomerSpec(
        email="luca.greco@example.it",
        full_name="Luca Greco",
        password=_DEMO_PASSWORD,
        phone="+39 320 613 7745",
        line1="Via San Biagio dei Librai 45",
        city="Napoli",
        province="NA",
        postal_code="80138",
        created_days_ago=88,
    ),
    CustomerSpec(
        email="chiara.moretti@example.it",
        full_name="Chiara Moretti",
        password=_DEMO_PASSWORD,
        phone="+39 342 508 9917",
        line1="Via Roma 102",
        city="Padova",
        province="PD",
        postal_code="35139",
        created_days_ago=54,
    ),
    CustomerSpec(
        email="alessandro.fabbri@example.it",
        full_name="Alessandro Fabbri",
        password=_DEMO_PASSWORD,
        phone="+39 328 334 6620",
        line1="Corso Cavour 33",
        city="Bari",
        province="BA",
        postal_code="70122",
        created_days_ago=32,
    ),
)

#: Acquirenti senza account: gli ordini «ospite» tengono la dashboard realistica.
GUESTS: tuple[GuestSpec, ...] = (
    GuestSpec(
        email="f.rinaldi@example.it",
        first_name="Federica",
        last_name="Rinaldi",
        line1="Via Garibaldi 19",
        city="Verona",
        province="VR",
        postal_code="37121",
        phone="+39 347 118 2245",
    ),
    GuestSpec(
        email="s.marchetti@example.it",
        first_name="Stefano",
        last_name="Marchetti",
        line1="Viale Trieste 76",
        city="Genova",
        province="GE",
        postal_code="16121",
        phone="+39 333 664 0128",
    ),
    GuestSpec(
        email="v.desantis@example.it",
        first_name="Valentina",
        last_name="De Santis",
        line1="Via Etnea 210",
        city="Catania",
        province="CT",
        postal_code="95131",
        phone="+39 366 209 7781",
    ),
    GuestSpec(
        email="p.gallo@example.it",
        first_name="Paola",
        last_name="Gallo",
        line1="Via Indipendenza 4",
        city="Trieste",
        province="TS",
        postal_code="34122",
        phone="+39 340 553 3390",
    ),
    GuestSpec(
        email="m.esposito@example.it",
        first_name="Martina",
        last_name="Esposito",
        line1="Via Duomo 145",
        city="Salerno",
        province="SA",
        postal_code="84121",
        phone="+39 351 774 2266",
    ),
    GuestSpec(
        email="a.villa@example.it",
        first_name="Adele",
        last_name="Villa",
        line1="Via Manzoni 58",
        city="Bergamo",
        province="BG",
        postal_code="24122",
        phone="+39 338 991 4407",
    ),
)


# --- coupon ---------------------------------------------------------------------------------

#: Niente «saldi»: in questa fascia lo sconto è un gesto di relazione (primo ordine,
#: consegna inclusa, anteprima su invito), non un cartello in vetrina.
COUPONS: tuple[CouponSpec, ...] = (
    CouponSpec(
        code="BENVENUTA10",
        kind="percent",
        value=1000,
        label="10% sul primo ordine",
        min_subtotal_cents=30000,
        max_discount_cents=15000,
        usage_limit=None,
        per_customer_limit=1,
        starts_days_ago=180,
        ends_days_ahead=365,
    ),
    CouponSpec(
        code="CONSEGNAINCLUSA",
        kind="free_shipping",
        value=0,
        label="Consegna assicurata inclusa, senza soglia",
        min_subtotal_cents=0,
        usage_limit=500,
        per_customer_limit=2,
        starts_days_ago=120,
        ends_days_ahead=120,
    ),
    CouponSpec(
        code="AURELIA50",
        kind="fixed",
        value=5000,
        label="50 € di sconto sopra 600 €",
        min_subtotal_cents=60000,
        usage_limit=200,
        per_customer_limit=1,
        starts_days_ago=90,
        ends_days_ahead=60,
    ),
    CouponSpec(
        code="ANTEPRIMA",
        kind="percent",
        value=1500,
        label="Anteprima privata sulla serie numerata (chiusa)",
        min_subtotal_cents=0,
        usage_limit=None,
        per_customer_limit=1,
        starts_days_ago=200,
        ended_days_ago=45,
    ),
)

#: Coupon utilizzabili negli ordini storici (ANTEPRIMA no: è scaduto e serve a dimostrare
#: il rifiuto in vetrina).
USABLE_COUPON_CODES: tuple[str, ...] = ("BENVENUTA10", "CONSEGNAINCLUSA", "AURELIA50")


# --- recensioni -----------------------------------------------------------------------------

#: Scritte come le scrive chi ha comprato: capienza misurata su oggetti reali, peso sulla
#: spalla dopo qualche ora, tenuta della pelle dopo mesi. Anche i difetti, perché una
#: vetrina con solo cinque stelle non la crede nessuno.
REVIEWS: tuple[ReviewSpec, ...] = (
    ReviewSpec(
        "borsa-a-mano-ortensia",
        "giulia.ferrari@example.it",
        5,
        "Tre anni e sembra nuova",
        "La uso cinque giorni su sette da tre anni: il saffiano non ha un graffio e i piedini "
        "hanno protetto il fondo. Ci sta un'agenda A5 con il portafoglio grande; il computer "
        "no, per quello ho preso la Camilla.",
        88,
    ),
    ReviewSpec(
        "borsa-a-mano-ortensia",
        "elena.conti@example.it",
        4,
        "La media è più capiente di quanto pensassi",
        "Presa la media in cuoio: dal vivo è quasi una piccola tote, più di come la immaginavo "
        "leggendo le misure. La tracolla inclusa è comoda ma la uso poco, la porto a mano.",
        54,
    ),
    ReviewSpec(
        "borsa-a-mano-ortensia",
        "marco.bianchi@example.it",
        5,
        "Regalo azzeccato",
        "L'ho regalata a mia moglie per un compleanno importante. Confezione impeccabile, "
        "sacchetto in cotone incluso, e la usa ogni giorno da sei mesi senza un segno.",
        31,
    ),
    ReviewSpec(
        "tote-camilla",
        "sara.lombardi@example.it",
        5,
        "Il portatile ci entra davvero",
        "Un 14 pollici nella tasca imbottita e le cartelline in piedi accanto: è l'unica tote "
        "in cui non devo piegare i documenti. Pesa un chilo vuota e dopo un'ora in piedi si "
        "sente, ma è il prezzo della pelle vera.",
        72,
    ),
    ReviewSpec(
        "tote-camilla",
        "chiara.moretti@example.it",
        4,
        "Il fondo doppiato si vede",
        "Dopo un anno di treni il fondo è intatto, ed è dove le mie tote precedenti si erano "
        "consumate. Togo una stella solo per la clip magnetica: avrei preferito una cerniera.",
        45,
    ),
    ReviewSpec(
        "tote-olga",
        "elena.conti@example.it",
        5,
        "Ha sostituito la borsa da lavoro",
        "Il soffietto è la cosa che uso di più: nei giorni normali resta chiusa e sottile, "
        "quando devo portare portatile e cartelle si allarga. La pelle al vegetale è scurita "
        "di un tono nei primi due mesi, esattamente come scrivono nella scheda.",
        66,
    ),
    ReviewSpec(
        "tote-olga",
        "davide.ricci@example.it",
        5,
        "Comprata per mia figlia",
        "Presa per la laurea. Mi ha convinto la ferramenta: ottone vero, non alluminio "
        "verniciato. La tracolla imbottita fa la differenza con il computer dentro.",
        24,
    ),
    ReviewSpec(
        "borsa-a-spalla-sabina",
        "giulia.ferrari@example.it",
        5,
        "Leggera come promesso",
        "620 grammi si sentono: la porto tutto il giorno senza la spalla indolenzita. La nappa "
        "lavata è morbidissima e in metropolitana la borsa si appiattisce sotto il braccio.",
        79,
    ),
    ReviewSpec(
        "borsa-a-spalla-sabina",
        "chiara.moretti@example.it",
        4,
        "Attenzione al cammello con i jeans nuovi",
        "Il cammello dal vivo è più chiaro che sul sito e con un paio di jeans nuovi ho preso "
        "una macchia di indaco sul retro. Si è schiarita con la crema, ma se lo sapevo prima "
        "prendevo il nero.",
        58,
    ),
    ReviewSpec(
        "borsa-a-spalla-sabina",
        "sara.lombardi@example.it",
        5,
        "La seconda che compro",
        "Avevo la nera da due anni e ho preso anche la cammello. Sulla prima la spallina si è "
        "lucidata dove appoggia, ma la pelle non si è mai spellata né screpolata.",
        20,
    ),
    ReviewSpec(
        "tracolla-vera",
        "sara.lombardi@example.it",
        5,
        "Tre soffietti, mai più senza",
        "Aprire e vedere tutto è la cosa che mi ha cambiato la giornata: niente più mani dentro "
        "a cercare le chiavi. Piccola, ma il telefono grande ci sta in piedi.",
        92,
    ),
    ReviewSpec(
        "tracolla-vera",
        "elena.conti@example.it",
        4,
        "Impeccabile, tracolla un filo corta per me",
        "Sono alta 1,78 e all'ultimo foro la borsa mi resta alta sul fianco. Per il resto "
        "niente da dire: il saffiano tiene la forma anche appesa a un gancio da mesi.",
        49,
    ),
    ReviewSpec(
        "tracolla-vera",
        "luca.greco@example.it",
        5,
        "Regalo di Natale",
        "Presa in cipria per mia sorella. Il colore dal vivo è più elegante di quanto sembri in "
        "foto, un beige rosato. Consegnata in due giorni con il sacchetto in cotone.",
        27,
    ),
    ReviewSpec(
        "clutch-serena",
        "chiara.moretti@example.it",
        5,
        "La chiusura a bacio fa il suo effetto",
        "Lo scatto si sente e la plissettatura non si è aperta dopo una decina di serate. Ci "
        "stanno telefono, carte e un rossetto, come dice la scheda: niente di più, e va bene così.",
        63,
    ),
    ReviewSpec(
        "clutch-serena",
        "giulia.ferrari@example.it",
        4,
        "Bella, la catenella è sottile",
        "La pochette è splendida. La catenella inclusa però è sottile e su un cappotto pesante "
        "scivola dalla spalla: la uso a mano o sopra un abito.",
        35,
    ),
    ReviewSpec(
        "mini-stella",
        "sara.lombardi@example.it",
        5,
        "Non balla quando cammino",
        "La catena corta è il motivo per cui l'ho scelta: la borsa sta ferma sotto l'ascella. "
        "Il trapuntato nasconde tutto, dopo un anno non si vede un segno.",
        41,
    ),
    ReviewSpec(
        "mini-stella",
        "elena.conti@example.it",
        4,
        "Piccola ma si trova tutto",
        "La bocca larga è la differenza rispetto alle altre mini che ho avuto: non devo "
        "svuotarla per trovare le carte. Con l'avorio attenzione ai jeans, come sempre.",
        18,
    ),
    ReviewSpec(
        "borsa-a-mano-livia",
        "giulia.ferrari@example.it",
        5,
        "Sta in piedi da sola",
        "Dettaglio piccolo che uso ogni giorno: la appoggio accanto alla sedia e non si "
        "accartoccia. Il vitello ha preso due pieghe sui manici e mi piace di più così.",
        70,
    ),
    ReviewSpec(
        "borsa-a-mano-livia",
        "alessandro.fabbri@example.it",
        4,
        "Cucitura a mano visibile",
        "Comprata per un anniversario. Si vede che il filo è di lino e che i punti sono "
        "irregolari nel modo giusto. Il cammello era esaurito, ho preso testa di moro e non "
        "me ne sono pentito.",
        22,
    ),
    ReviewSpec(
        "tracolla-nina",
        "chiara.moretti@example.it",
        5,
        "La prima, e non l'ultima",
        "Presa per provare il marchio senza spendere troppo: il telefono da 6,7 pollici ci "
        "entra con la cover, più carte e chiavi. Dopo sei mesi non si è deformata.",
        33,
    ),
    ReviewSpec(
        "tracolla-anita",
        "giulia.ferrari@example.it",
        4,
        "Il sacco interno è comodissimo",
        "Tiro fuori il sacco e la svuoto in un colpo: ottima idea. La coulisse si allenta un po' "
        "durante il giorno e va ristretta, ma è il difetto di tutti i secchielli.",
        51,
    ),
    ReviewSpec(
        "clutch-perla",
        "elena.conti@example.it",
        5,
        "Un gioiello più che una borsa",
        "Il fermaglio smaltato è montato perfettamente e non ha un millimetro di gioco. Ci sta "
        "il minimo indispensabile, ma per una cena è esattamente quello che serve.",
        15,
    ),
    ReviewSpec(
        "tote-rosa",
        "sara.lombardi@example.it",
        4,
        "La borsa del sabato, letteralmente",
        "Tela robusta e manici in cuoio che stanno già scurendo. Non ha fodera, quindi le penne "
        "senza cappuccio sono un rischio. Al mercato ci sta tutto quello che serve.",
        29,
    ),
    ReviewSpec(
        "borsa-a-mano-regina",
        "davide.ricci@example.it",
        5,
        "Numero 14 di 60",
        "Ho aspettato l'apertura e ne ho presa una. Il numero è inciso a caldo dietro la patta e "
        "nel cartoncino c'era il nome di chi l'ha cucita. La lucidatura a cera è di un'altra "
        "categoria rispetto a qualunque altra borsa che abbiamo in casa.",
        9,
    ),
    ReviewSpec(
        "tote-vittoria",
        "chiara.moretti@example.it",
        5,
        "Lotto unico, e si vede",
        "Ho il numero 7 e il tono è identico a quello della scheda del lotto. È pesante, un "
        "chilo e tre, quindi la porto a mano o con la tracolla: sulla spalla nuda no.",
        12,
    ),
)


# --- impostazioni del negozio ---------------------------------------------------------------


def store_settings_rows() -> tuple[tuple[str, object, str], ...]:
    """(chiave, valore JSONB, descrizione). I valori seguono `app.core.config.settings`
    dove il dato è tecnico (valuta, IVA, spedizione) e i letterali di questo modulo dove è
    identità del marchio, così l'API `/store/settings` risponde coerentemente al contratto § 1."""
    return (
        ("store_name", STORE_NAME, "Nome mostrato in vetrina e nelle email"),
        ("currency", settings.CURRENCY, "Valuta ISO 4217 dell'intero catalogo"),
        (
            "shipping_flat_cents",
            settings.SHIPPING_FLAT_CENTS,
            "Spedizione assicurata standard in centesimi (2-3 giorni lavorativi)",
        ),
        (
            "shipping_express_cents",
            settings.SHIPPING_EXPRESS_CENTS,
            "Spedizione assicurata express in centesimi (24 ore)",
        ),
        (
            "free_shipping_threshold_cents",
            FREE_SHIPPING_THRESHOLD_CENTS,
            "Soglia di spedizione gratuita, valutata sul subtotale dopo lo sconto",
        ),
        (
            "default_tax_rate_bp",
            settings.DEFAULT_TAX_RATE_BP,
            "Aliquota IVA predefinita in basis point (2200 = 22%)",
        ),
        ("support_email", SUPPORT_EMAIL, "Indirizzo di assistenza clienti"),
        ("store_tagline", STORE_TAGLINE, "Sottotitolo della vetrina"),
        ("returns_days", 30, "Giorni di diritto di recesso dichiarati in vetrina"),
        (
            "shipping_eta_days",
            {"standard": 3, "express": 1},
            "Giorni stimati di consegna per metodo di spedizione",
        ),
        (
            "social_links",
            {
                "instagram": "https://instagram.com/aurelia",
                "pinterest": "https://pinterest.com/aurelia",
            },
            "Profili social mostrati nel footer",
        ),
    )


# --- parametri dello storico ordini ---------------------------------------------------------


@dataclass(frozen=True)
class OrderPlan:
    """Parametri della generazione dello storico ordini (dashboard admin)."""

    #: Seme fisso: la stessa distribuzione a ogni esecuzione ⇒ idempotenza.
    rng_seed: int = 20260725
    #: Quanti ordini generare (il contratto chiede 60-90).
    count: int = 78
    #: Su quanti giorni distribuirli.
    span_days: int = 120
    #: Ordini forzati sul cliente demo, così «I miei ordini» non è mai vuoto.
    demo_customer_orders: int = 9
    #: Quota di ordini senza account.
    guest_share: float = 0.28
    #: Quota di ordini con coupon applicato.
    coupon_share: float = 0.18
    #: Quota di ordini con spedizione express.
    express_share: float = 0.2
    #: Carrelli abbandonati da lasciare in giro (utili alle viste admin).
    abandoned_carts: int = 24
    #: Moltiplicatori del volume per giorno della settimana (lun=0 … dom=6).
    weekday_weights: tuple[float, ...] = (1.10, 1.00, 1.00, 1.05, 1.20, 1.70, 1.55)
    #: Distribuzione oraria: (ora, peso). Picco a pranzo e dopo cena.
    # fmt: off
    hour_weights: tuple[tuple[int, float], ...] = (
        (8, 0.5), (9, 1.0), (10, 1.6), (11, 1.8), (12, 1.5), (13, 1.2),
        (14, 1.0), (15, 1.1), (16, 1.3), (17, 1.4), (18, 1.7), (19, 1.6),
        (20, 1.4), (21, 2.0), (22, 1.9), (23, 1.1), (0, 0.4), (7, 0.3),
    )
    # fmt: on


ORDER_PLAN = OrderPlan()

#: Corrieri usati negli ordini spediti, con il prefisso del numero di tracking.
CARRIERS: tuple[tuple[str, str], ...] = (
    ("BRT", "BRT"),
    ("GLS", "GLS"),
    ("Poste Italiane", "IT"),
    ("DHL Express", "DHL"),
)

#: Marche di carta usate nei pagamenti finti.
CARD_BRANDS: tuple[tuple[str, str], ...] = (
    ("visa", "4242"),
    ("mastercard", "5454"),
    ("visa", "1881"),
    ("amex", "0005"),
    ("mastercard", "3220"),
)

#: Note delle clienti, lasciate su alcuni ordini.
CUSTOMER_NOTES: tuple[str, ...] = (
    "Se non sono in casa lasciate il pacco dal portiere, grazie.",
    "È un regalo: nessuna fattura dentro al pacco, per favore.",
    "Citofono secondo campanello, il primo non funziona.",
    "Consegna preferibilmente di mattina, dopo le 9.",
    "Aggiungete il sacchetto in cotone: è un regalo di compleanno.",
)

#: Note interne dell'amministrazione, su pochi ordini.
INTERNAL_NOTES: tuple[str, ...] = (
    "Cliente ricorrente: aggiungere sacchetto in cotone e scheda di manutenzione.",
    "Indirizzo verificato al telefono.",
    "Cammello in ritardo dalla concia, cliente avvisata.",
)

#: Motivi di rimborso.
REFUND_REASONS: tuple[str, ...] = (
    "Pelle segnata sul fondo alla consegna",
    "Reso entro 30 giorni, diritto di recesso",
    "Colore diverso dalle aspettative della cliente",
    "Misura più piccola del previsto",
)

#: Motivi di annullamento.
CANCEL_REASONS: tuple[str, ...] = (
    "Annullato dalla cliente prima della spedizione",
    "Indirizzo di spedizione incompleto, cliente non raggiungibile",
    "Pagamento non completato entro i termini",
    "Ordine duplicato per errore",
)
