"""Standard sectors for events, guessed from the industry, name and description.

The list is what the team filters by on the Events page. A guess only fills an empty sectors field;
sectors someone picked by hand are never replaced.
"""
import re

# (label, pattern on lower-case text). Order is the order of the filter chips.
EVENT_SECTORS = [
    ("Auto", r"\bauto(motive|mobile|mobiles|s)?\b|\bvehicles?\b|motor ?show|two[- ]wheelers?|\b[23]w\b|\bcars?\b|"
             r"\btractors?\b|\btrucks?\b|commercial vehicle|\bbus(es)?\b|cycle show|bicycle|car ?show|\bvahan\b"),
    ("Auto ancillary", r"auto ?(parts|components?|ancillar\w*|aftermarket|spares?|tech)|automechanika|\btyres?\b|\btires?\b|"
                       r"spare parts|\bacma\b|lubricants?|garage equipment|auto expo components"),
    ("EV & mobility", r"electric vehicles?|\bev\b|\bevs\b|e-?mobility|\be-?bikes?\b|\bcharging\b|\bmobility\b|battery show"),
    ("Pharma", r"\bpharm\w*|\bcphi\b|\bp-?mec\b|\bdrugs?\b|formulations?|biotech\w*|bio-?pharma|nutraceutical\w*|"
               r"active pharmaceutical|\bapi\b"),
    ("Healthcare & medical", r"medical|health ?care|hospitals?|diagnostic\w*|medtech|dental|surgical|medicare|"
                             r"\bhealth\b|ayurved\w*|wellness|veterinary"),
    ("IT & software", r"\bsoftware\b|\bsaas\b|\bcloud\b|artificial intelligence|data science|\bdata ?cent(er|re)s?\b|"
                      r"cyber ?security|\bcio\b|information technology|blockchain|deep ?tech|\bfintech\b|digital transformation|"
                      r"\bstartups?\b|\bgen ?ai\b|machine learning|\berp\b|digital marketing|digimarcon"),
    ("Electronics & semiconductors", r"electronics?|semiconductors?|\bchips?\b|chipcon|\bpcbs?\b|embedded|\besdm\b|"
                                     r"electronica|productronica"),
    ("Electrical & lighting", r"electrical|\blighting\b|\bled\b|cables?|\bwires?\b|switchgear|transformers?|elecrama|"
                              r"lighting world"),
    ("Telecom", r"telecom\w*|\b5g\b|broadband|mobile congress|\bimc\b|optical fib(er|re)"),
    ("Construction & infra", r"construction|infrastructure|\binfra\b|excon|bauma|\broads?\b|bridges?|tunnel\w*|highways?|"
                             r"cranes?|earth ?moving|smart cit(y|ies)|concrete|equipment rental|\bbuild(con)?\b|"
                             r"earthcon|matecia|\bconx\b"),
    ("Building materials", r"building materials?|\bcement\b|\btiles?\b|ceramics?|sanitary ?ware|\bbath\b|plywood|laminates?|"
                           r"\bpaints?\b|\bglass\b|marble|granite|\bstone\b|hardware|\bdoors?\b|windows|fa[cç]ade|roofing|"
                           r"architect\w*|acetech|\bwood\b|\bkitchens?\b"),
    ("Real estate", r"real ?estate|property expo|\bproperty\b|realty|housing|homebuyers?"),
    ("Steel & metals", r"\bsteel\b|\bmetals?\b|metallurg\w*|alumin(i)?um|copper|foundry|castings?|forg(e|ing)|alloys?|"
                       r"\bferro\b|stainless|\bzinc\b|wire ?(and|&) ?cable"),
    ("Pipes & fittings", r"\bpipes?\b|\btubes?\b|fittings|\bvalves?\b|plumbing|pipe ?(and|&) ?tube"),
    ("Capital goods & machinery", r"machine tools?|machinery|\bindustrial\b|manufacturing|automation|robotics?|\bcnc\b|imtex|"
                                  r"acmee|\bpumps?\b|compressors?|hydraulic\w*|pneumatic\w*|welding|fabrication|"
                                  r"material handling|\bengineering\b|capital goods|\bfactory\b|tooling|metal ?forming|"
                                  r"\bmachines?\b|\bndt\b|testing|instrumentation|measurement|motion control|"
                                  r"subcontract\w*|indomach|engitech|indus-?tech"),
    ("Chemicals", r"chemicals?|petrochemicals?|\bdyes?\b|pigments?|agro ?chemicals?|fertili[sz]ers?|coatings?|adhesives?|"
                  r"specialty chem\w*|chemtech|chemspec"),
    ("Plastics & packaging", r"plastics?|polymers?|packag\w*|\bpack(ex|plus|tech|print)\b|labels?|\brubber\b|plastindia|propak|"
                             r"plastivision|moulds?|\bmold(s|ing)?\b"),
    ("Textiles & apparel", r"textiles?|garments?|apparel|\byarns?\b|fabrics?|denim|weav\w*|knit\w*|\bfib(er|re)s?\b|"
                           r"sewing|technotex|home ?textiles?|\bspinning\b|\bitme\b|\bsilk\b|sarees?"),
    ("Fashion & lifestyle", r"fashion|lifestyle|footwear|\bshoes?\b|leather|intimate|lingerie|intimasia|accessories|"
                            r"luggage|\bbags?\b|handicrafts?|\bgifts?\b|\btoys?\b|eyewear|\bwatches\b"),
    ("Beauty & personal care", r"beauty|cosmetics?|cosmoprof|\bsalons?\b|personal care|fragrances?|perfumes?|\bhair\b|skin ?care|\bspa\b"),
    ("Gems & jewellery", r"jewell?ery|jewelry|\bgems?\b|diamonds?|\bgold\b|\bsilver\b|\biijs\b"),
    ("Food & FMCG", r"food|beverages?|\bf ?& ?b\b|\bfmcg\b|baker(y|s)|confectioner\w*|snacks?|spices?|\btea\b|coffee|"
                    r"\bwines?\b|spirits|liquor|\bbeer\b|horeca|aahar|restaurants?|\bgrocery\b|organic|edible oil|"
                    r"ice ?cream|chocolate|agarbatti|incense|pooja"),
    ("Dairy", r"dairy|\bmilk\b|\bghee\b|cheese"),
    ("Agriculture", r"\bagri\w*|agricultur\w*|\bfarm(s|ing|er|ers)?\b|horticultur\w*|\bseeds?\b|irrigation|poultry|"
                    r"livestock|fisher(y|ies)|aqua\w*|kisan|krishi|\bleaf\b|tobacco|\bsugar\b"),
    ("Energy & power", r"\benergy\b|\bpower\b|electricity|transmission|\bgrid\b|batter(y|ies)|energy storage|nuclear|"
                       r"\bcoal\b|utilities|\bthermal\b|india energy week"),
    ("Renewables", r"\bsolar\b|\bwind\b|renewables?|green energy|clean energy|hydrogen|biofuels?|biogas|ethanol|"
                   r"\bre-?invest\b|intersolar|green hydrogen"),
    ("Oil & gas", r"\boil\b|\bgas\b|petroleum|\blng\b|\bcng\b|refiner(y|ies)|upstream|offshore"),
    ("Defence & aerospace", r"defen[cs]e|aerospace|aviation|drones?|\buav\b|\bspace\b|satellites?|air ?show|aero india|"
                            r"military|homeland security|\bdefexpo\b|wings india"),
    ("Railways", r"railways?|\brail\b|metro rail|\bmetro\b|locomotives?|rolling stock"),
    ("Logistics & warehousing", r"logistics?|warehous\w*|supply chain|cold chain|shipping|\bports?\b|maritime|freight|"
                                r"cargo|\btransport\w*|intralogistics"),
    ("Furniture & interiors", r"furniture|interiors?|home d[eé]cor|\bdecor\b|furnishing\w*|mattress\w*|\bhome ?tech\b|"
                              r"\bwofx\b|furnitech|kitchen"),
    ("Consumer durables", r"consumer electronics|appliances?|durables?|\bhvac\b|air ?condition\w*|\bacr\b|white goods|"
                          r"\bfans?\b|mobile phones?|smartphones?|refrigerat\w*|acrex"),
    ("Retail & franchise", r"\bretail\w*|franchis\w*|e-?commerce|\bd2c\b|shopping|\bmalls?\b"),
    ("Banking & finance", r"\bbank(s|ing)?\b|insurance|\bnbfcs?\b|financ(e|ial)|\bwealth\b|capital markets?|\bstock\b|"
                          r"\bbroker\w*|\binvestor\w*|\bipo\b|microfinance|payments?"),
    ("Education", r"educat\w*|edtech|universit(y|ies)|study abroad|\bschools?\b|admissions?|career fair"),
    ("Travel & hospitality", r"\btravel\b|touris\w*|hotels?|hospitality|\bmice\b|\bsatte\b"),
    ("Water & environment", r"\bwater\b|wastewater|environment\w*|\bwaste\b|recycl\w*|pollution|sustainab\w*|circular|"
                            r"e-?waste|\bscrap\b|green building|\bifat\b|ecomondo"),
    ("Mining & minerals", r"\bmining\b|\bminerals?\b|\bquarr(y|ying)\b|iron ore|\bcoal\b|\bmines?\b"),
    ("Printing & paper", r"\bprint\w*|\bpaper(ex)?\b|publishing|signage|\bbooks?\b|bookfair|stationery"),
    ("Media & entertainment", r"\bmedia\b|broadcast\w*|\bfilms?\b|animation|pro audio|\baudio\b|\bav\b|\bpalm\b|music|"
                              r"entertainment|\bgaming\b|comic ?con"),
    ("Safety & security", r"\bfire\b|(?<!cyber )(?<!cyber-)\bsecurity\b|\bhse\b|disaster|surveillance|\bcctv\b|"
                          r"industrial safety|safety expo|safety (and|&) security"),
    ("Multi-sector", r"multi-?sector|consumer fair|trade fair \(iitf\)|\biitf\b|international trade fair|swadeshi mela"),
]
_COMPILED = [(label, re.compile(rx)) for label, rx in EVENT_SECTORS]
# Case-sensitive: "IT" and "AI" as written in names / industries (lower-casing would match every "it")
_UPPER = [("IT & software", re.compile(r"\bIT\b|\bAI\b|\bICT\b|\bIoT\b|\bSaaS\b"))]
LABELS = [label for label, _ in EVENT_SECTORS]


def _hits(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    if not text:
        return out
    low = text.lower()
    for label, rx in _COMPILED:
        n = len(rx.findall(low))
        if n:
            out[label] = n
    for label, rx in _UPPER:
        n = len(rx.findall(text))
        if n:
            out[label] = out.get(label, 0) + n
    return out


def classify(industry: str | None, name: str | None, description: str | None = None,
             extra: str | None = None, limit: int = 4) -> list[str]:
    """Sectors for one event: what the industry and name say, plus strong signals from the description."""
    primary = _hits(f"{industry or ''} | {name or ''}")
    # "Why it matters" talks about investors in general; only the part before it describes the expo
    desc = re.split(r"(?i)why it matters", description or "")[0]
    secondary = _hits(f"{desc} | {extra or ''}")
    picked = sorted(primary, key=lambda k: -primary[k])
    if not picked:
        picked = sorted(secondary, key=lambda k: -secondary[k])[:2]
    else:
        picked += [k for k in sorted(secondary, key=lambda k: -secondary[k]) if secondary[k] >= 3 and k not in picked]
    # an expo "for" investors is rare: drop Banking & finance when it's only from generic wording
    if "Banking & finance" in picked and "Banking & finance" not in primary:
        picked.remove("Banking & finance")
    order = {label: i for i, label in enumerate(LABELS)}
    return sorted(picked[:limit], key=lambda k: order[k])


def pack(labels: list[str]) -> str | None:
    labels = [l for l in labels if l in LABELS]
    return "|" + "|".join(dict.fromkeys(labels)) + "|" if labels else None
