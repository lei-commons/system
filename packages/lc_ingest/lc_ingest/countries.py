"""Country names as registers write them, to ISO 3166 codes.

Registers name the country an entity was formed in, or where its head office is, in words: "CANADA", "Cayman
Islands", "ONTARIO, CANADA", or in Japanese, the start of a foreign company's head-office address ("アメリカ合衆国
デラウェア州…"). The mappers used to leave these out, so the records had neither a jurisdiction nor a country and
were anomalous (the production replay of 2026-12-26: about 40,000 records). Only an exact name (or code) is read;
anything else stays unknown, never guessed.
"""

from __future__ import annotations

import re
import unicodedata

# ISO 3166-1 alpha-2, then the English names and common variants registers use (matched case-insensitively,
# ignoring punctuation and "THE").
_TABLE = """
AD|Andorra
AE|United Arab Emirates|UAE|U.A.E.
AF|Afghanistan
AG|Antigua and Barbuda|Antigua
AI|Anguilla
AL|Albania
AM|Armenia
AO|Angola
AR|Argentina
AS|American Samoa
AT|Austria
AU|Australia
AW|Aruba
AZ|Azerbaijan
BA|Bosnia and Herzegovina|Bosnia
BB|Barbados
BD|Bangladesh
BE|Belgium
BF|Burkina Faso
BG|Bulgaria
BH|Bahrain
BI|Burundi
BJ|Benin
BM|Bermuda
BN|Brunei|Brunei Darussalam
BO|Bolivia
BQ|Bonaire|Caribbean Netherlands
BR|Brazil|Brasil
BS|Bahamas|The Bahamas|Commonwealth of the Bahamas
BT|Bhutan
BW|Botswana
BY|Belarus
BZ|Belize
CA|Canada
CD|Democratic Republic of the Congo|Congo, Democratic Republic|DR Congo
CF|Central African Republic
CG|Republic of the Congo|Congo
CH|Switzerland
CI|Cote d'Ivoire|Ivory Coast
CK|Cook Islands
CL|Chile
CM|Cameroon
CN|China|People's Republic of China|PRC|P.R. China
CO|Colombia
CR|Costa Rica
CU|Cuba
CV|Cape Verde|Cabo Verde
CW|Curacao
CY|Cyprus
CZ|Czech Republic|Czechia
DE|Germany|Federal Republic of Germany
DJ|Djibouti
DK|Denmark
DM|Dominica
DO|Dominican Republic
DZ|Algeria
EC|Ecuador
EE|Estonia
EG|Egypt
ES|Spain
ET|Ethiopia
FI|Finland
FJ|Fiji
FK|Falkland Islands
FM|Micronesia|Federated States of Micronesia
FO|Faroe Islands
FR|France
GA|Gabon
GB|United Kingdom|UK|U.K.|Great Britain|England|England and Wales|Scotland|Wales|Northern Ireland|United Kingdom of Great Britain and Northern Ireland
GD|Grenada
GE|Georgia (country)|Republic of Georgia
GG|Guernsey
GH|Ghana
GI|Gibraltar
GL|Greenland
GM|Gambia|The Gambia
GN|Guinea
GQ|Equatorial Guinea
GR|Greece
GT|Guatemala
GU|Guam
GY|Guyana
HK|Hong Kong|Hong Kong SAR|Hong Kong, China
HN|Honduras
HR|Croatia
HT|Haiti
HU|Hungary
ID|Indonesia
IE|Ireland|Republic of Ireland
IL|Israel
IM|Isle of Man
IN|India
IQ|Iraq
IR|Iran
IS|Iceland
IT|Italy
JE|Jersey
JM|Jamaica
JO|Jordan
JP|Japan
KE|Kenya
KG|Kyrgyzstan
KH|Cambodia
KI|Kiribati
KN|Saint Kitts and Nevis|St. Kitts and Nevis|Nevis
KR|South Korea|Korea|Republic of Korea|Korea, Republic of|Korea (South)
KW|Kuwait
KY|Cayman Islands|Cayman|Grand Cayman
KZ|Kazakhstan
LA|Laos
LB|Lebanon
LC|Saint Lucia|St. Lucia
LI|Liechtenstein
LK|Sri Lanka
LR|Liberia
LS|Lesotho
LT|Lithuania
LU|Luxembourg
LV|Latvia
LY|Libya
MA|Morocco
MC|Monaco
MD|Moldova
ME|Montenegro
MG|Madagascar
MH|Marshall Islands|Republic of the Marshall Islands
MK|North Macedonia|Macedonia
ML|Mali
MM|Myanmar|Burma
MN|Mongolia
MO|Macau|Macao
MP|Northern Mariana Islands
MT|Malta
MU|Mauritius
MV|Maldives
MW|Malawi
MX|Mexico
MY|Malaysia
MZ|Mozambique
NA|Namibia
NC|New Caledonia
NE|Niger
NG|Nigeria
NI|Nicaragua
NL|Netherlands|The Netherlands|Holland
NO|Norway
NP|Nepal
NZ|New Zealand
OM|Oman
PA|Panama
PE|Peru
PG|Papua New Guinea
PH|Philippines
PK|Pakistan
PL|Poland
PR|Puerto Rico
PS|Palestine
PT|Portugal
PW|Palau
PY|Paraguay
QA|Qatar
RO|Romania
RS|Serbia
RU|Russia|Russian Federation
RW|Rwanda
SA|Saudi Arabia
SB|Solomon Islands
SC|Seychelles
SE|Sweden
SG|Singapore
SI|Slovenia
SK|Slovakia|Slovak Republic
SL|Sierra Leone
SM|San Marino
SN|Senegal
SR|Suriname
SV|El Salvador
SX|Sint Maarten
SZ|Eswatini|Swaziland
TC|Turks and Caicos Islands|Turks and Caicos
TH|Thailand
TN|Tunisia
TO|Tonga
TR|Turkey|Turkiye
TT|Trinidad and Tobago|Trinidad
TW|Taiwan|Republic of China|Taiwan, Province of China
TZ|Tanzania
UA|Ukraine
UG|Uganda
US|United States|United States of America|USA|U.S.A.|U.S.|America
UY|Uruguay
UZ|Uzbekistan
VC|Saint Vincent and the Grenadines|St. Vincent and the Grenadines
VE|Venezuela
VG|British Virgin Islands|Virgin Islands, British|BVI|B.V.I.|Virgin Islands (British)
VI|U.S. Virgin Islands|US Virgin Islands|Virgin Islands, U.S.|United States Virgin Islands
VN|Vietnam|Viet Nam
VU|Vanuatu
WS|Samoa
YE|Yemen
ZA|South Africa
ZM|Zambia
ZW|Zimbabwe
"""

# Canada's provinces and territories: an entity formed in one has that subdivision as its jurisdiction (ISO 3166-2,
# as GLEIF writes it).
CA_PROVINCES = {
    "ALBERTA": "AB", "BRITISH COLUMBIA": "BC", "MANITOBA": "MB", "NEW BRUNSWICK": "NB",
    "NEWFOUNDLAND AND LABRADOR": "NL", "NEWFOUNDLAND": "NL", "NOVA SCOTIA": "NS", "NORTHWEST TERRITORIES": "NT",
    "NUNAVUT": "NU", "ONTARIO": "ON", "PRINCE EDWARD ISLAND": "PE", "QUEBEC": "QC", "SASKATCHEWAN": "SK",
    "YUKON": "YT",
}

# The start of a foreign company's head-office address in Japan's corporate-number data (国税庁法人番号).
JA_NAMES = {
    "アメリカ合衆国": "US", "米国": "US", "アメリカ": "US", "中華人民共和国": "CN", "中国": "CN", "大韓民国": "KR",
    "韓国": "KR", "英国": "GB", "イギリス": "GB", "グレートブリテン及び北アイルランド連合王国": "GB", "連合王国": "GB",
    "香港": "HK", "台湾": "TW", "シンガポール共和国": "SG", "シンガポール": "SG", "ドイツ連邦共和国": "DE", "ドイツ": "DE",
    "フランス共和国": "FR", "フランス": "FR", "オランダ王国": "NL", "オランダ": "NL", "スイス連邦": "CH", "スイス": "CH",
    "ケイマン諸島": "KY", "英領ケイマン諸島": "KY", "英領バージン諸島": "VG", "英領ヴァージン諸島": "VG",
    "イギリス領ヴァージン諸島": "VG", "ルクセンブルク大公国": "LU", "ルクセンブルク": "LU", "アイルランド": "IE",
    "オーストラリア連邦": "AU", "オーストラリア": "AU", "カナダ": "CA", "インド": "IN", "タイ王国": "TH", "タイ": "TH",
    "マレーシア": "MY", "フィリピン共和国": "PH", "フィリピン": "PH", "インドネシア共和国": "ID", "インドネシア": "ID",
    "ベトナム社会主義共和国": "VN", "ベトナム": "VN", "イタリア共和国": "IT", "イタリア": "IT", "スペイン王国": "ES",
    "スペイン": "ES", "スウェーデン王国": "SE", "スウェーデン": "SE", "デンマーク王国": "DK", "デンマーク": "DK",
    "ノルウェー王国": "NO", "ノルウェー": "NO", "フィンランド共和国": "FI", "フィンランド": "FI", "ベルギー王国": "BE",
    "ベルギー": "BE", "オーストリア共和国": "AT", "オーストリア": "AT", "イスラエル国": "IL", "イスラエル": "IL",
    "ニュージーランド": "NZ", "バミューダ": "BM", "バミューダ諸島": "BM", "ブラジル連邦共和国": "BR", "ブラジル": "BR",
    "メキシコ合衆国": "MX", "メキシコ": "MX", "ロシア連邦": "RU", "ロシア": "RU", "アラブ首長国連邦": "AE",
    "サウジアラビア王国": "SA", "サウジアラビア": "SA", "マカオ": "MO", "パナマ共和国": "PA", "パナマ": "PA",
    "リヒテンシュタイン公国": "LI", "リベリア共和国": "LR", "リベリア": "LR", "マーシャル諸島共和国": "MH",
    "マーシャル諸島": "MH", "キプロス共和国": "CY", "キプロス": "CY", "マルタ共和国": "MT", "マルタ": "MT",
    "ポルトガル共和国": "PT", "ポルトガル": "PT", "ギリシャ共和国": "GR", "ギリシャ": "GR", "ポーランド共和国": "PL",
    "ポーランド": "PL", "チェコ共和国": "CZ", "チェコ": "CZ", "ハンガリー": "HU", "トルコ共和国": "TR", "トルコ": "TR",
    "南アフリカ共和国": "ZA", "南アフリカ": "ZA", "エジプト・アラブ共和国": "EG", "エジプト": "EG", "パキスタン": "PK",
    "バングラデシュ人民共和国": "BD", "バングラデシュ": "BD", "スリランカ": "LK", "ミャンマー": "MM", "カンボジア王国": "KH",
    "カンボジア": "KH", "モンゴル国": "MN", "モンゴル": "MN", "カタール国": "QA", "カタール": "QA", "クウェート国": "KW",
    "クウェート": "KW", "チリ共和国": "CL", "チリ": "CL", "アルゼンチン共和国": "AR", "アルゼンチン": "AR",
    "ペルー共和国": "PE", "ペルー": "PE", "コロンビア共和国": "CO", "コロンビア": "CO", "ガーンジー": "GG", "ジャージー": "JE",
    "マン島": "IM", "ジブラルタル": "GI", "モーリシャス共和国": "MU", "モーリシャス": "MU", "セーシェル共和国": "SC",
    "セーシェル": "SC", "バハマ国": "BS", "バハマ": "BS",
}


def _norm(text) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    text = re.sub(r"[^A-Za-z0-9 ]+", " ", text.replace("&", " AND ")).upper()
    words = [w for w in text.split() if w != "THE"]
    return " ".join(words)


NAMES = {}
CODES = set()
for _line in _TABLE.strip().splitlines():
    _code, *_names = _line.split("|")
    CODES.add(_code)
    for _name in _names:
        NAMES[_norm(_name)] = _code


def country_code(text) -> str | None:
    """'CANADA', 'Cayman Islands', 'GB', 'Korea, Republic of' -> an ISO 3166-1 code; anything else -> None.
    A two-letter value is read as a code only when it is one; three-letter codes aren't read (they collide with
    abbreviations)."""
    raw = " ".join(str(text or "").split())
    if len(raw) == 2 and raw.upper() in CODES:
        return raw.upper()
    return NAMES.get(_norm(raw))


def jurisdiction_of(text) -> str | None:
    """A place of formation written in words, outside the US states: a country ('KY'), or a Canadian province
    ('CA-ON'), also as 'ONTARIO, CANADA' or 'CANADA - ONTARIO'. None when it isn't exactly one of these."""
    norm = _norm(text)
    if not norm:
        return None
    if norm in CA_PROVINCES:
        return f"CA-{CA_PROVINCES[norm]}"
    for sep in (",", " - ", "/", "(", ";"):
        if sep in str(text):
            parts = [_norm(p) for p in re.split(re.escape(sep) if sep != "(" else r"[()]", str(text)) if _norm(p)]
            if len(parts) == 2:
                a, b = parts
                for province, country in ((a, b), (b, a)):
                    if country_code(country) == "CA" and province in CA_PROVINCES:
                        return f"CA-{CA_PROVINCES[province]}"
                codes = {country_code(a), country_code(b)} - {None}
                if len(codes) == 1:
                    return codes.pop()
    return country_code(text)


def japanese_country(address) -> str | None:
    """The country of an address abroad as Japan's data writes it: in Japanese it starts with the country
    ('アメリカ合衆国デラウェア州…' -> 'US'); in English it ends with it, after a comma ('…, Wilmington, Delaware,
    U.S.A.' -> 'US'). None when neither names one exactly."""
    text = unicodedata.normalize("NFKC", str(address or "")).strip().lstrip("（(").strip()
    best = None
    for name, code in JA_NAMES.items():
        if text.startswith(name) and (best is None or len(name) > len(best[0])):
            best = (name, code)
    if best:
        return best[1]
    return country_code(text.rsplit(",", 1)[1]) if "," in text else None


# ISO 3166-1 alpha-3, read only from a column that holds such codes (country_code doesn't read three letters, which
# collide with abbreviations elsewhere).
_ALPHA3 = """
AND AD ARE AE AFG AF ATG AG AIA AI ALB AL ARM AM AGO AO ARG AR ASM AS AUT AT AUS AU ABW AW AZE AZ BIH BA BRB BB
BGD BD BEL BE BFA BF BGR BG BHR BH BDI BI BEN BJ BMU BM BRN BN BOL BO BES BQ BRA BR BHS BS BTN BT BWA BW BLR BY
BLZ BZ CAN CA COD CD CAF CF COG CG CHE CH CIV CI COK CK CHL CL CMR CM CHN CN COL CO CRI CR CUB CU CPV CV CUW CW
CYP CY CZE CZ DEU DE DJI DJ DNK DK DMA DM DOM DO DZA DZ ECU EC EST EE EGY EG ESP ES ETH ET FIN FI FJI FJ FLK FK
FSM FM FRO FO FRA FR GAB GA GBR GB GRD GD GEO GE GGY GG GHA GH GIB GI GRL GL GMB GM GIN GN GNQ GQ GRC GR GTM GT
GUM GU GUY GY HKG HK HND HN HRV HR HTI HT HUN HU IDN ID IRL IE ISR IL IMN IM IND IN IRQ IQ IRN IR ISL IS ITA IT
JEY JE JAM JM JOR JO JPN JP KEN KE KGZ KG KHM KH KIR KI KNA KN KOR KR KWT KW CYM KY KAZ KZ LAO LA LBN LB LCA LC
LIE LI LKA LK LBR LR LSO LS LTU LT LUX LU LVA LV LBY LY MAR MA MCO MC MDA MD MNE ME MDG MG MHL MH MKD MK MLI ML
MMR MM MNG MN MAC MO MNP MP MLT MT MUS MU MDV MV MWI MW MEX MX MYS MY MOZ MZ NAM NA NCL NC NER NE NGA NG NIC NI
NLD NL NOR NO NPL NP NZL NZ OMN OM PAN PA PER PE PNG PG PHL PH PAK PK POL PL PRI PR PSE PS PRT PT PLW PW PRY PY
QAT QA ROU RO SRB RS RUS RU RWA RW SAU SA SLB SB SYC SC SWE SE SGP SG SVN SI SVK SK SLE SL SMR SM SEN SN SUR SR
SLV SV SXM SX SWZ SZ TCA TC THA TH TUN TN TON TO TUR TR TTO TT TWN TW TZA TZ UKR UA UGA UG USA US URY UY UZB UZ
VCT VC VEN VE VGB VG VIR VI VNM VN VUT VU WSM WS YEM YE ZAF ZA ZMB ZM ZWE ZW
"""
ALPHA3 = dict(zip(_ALPHA3.split()[0::2], _ALPHA3.split()[1::2]))


def alpha3_code(text) -> str | None:
    """'USA' -> 'US', 'DEU' -> 'DE', for a column that holds ISO alpha-3 codes; anything else -> None."""
    return ALPHA3.get(" ".join(str(text or "").split()).upper())


# Country names in French, as Québec's register writes them (matched like the English names: case, accents and
# punctuation ignored).
_TABLE_FR = """
US|États-Unis|États-Unis d'Amérique|É.-U.
GB|Royaume-Uni|Angleterre|Écosse|Pays de Galles|Grande-Bretagne
DE|Allemagne
CH|Suisse
IT|Italie
ES|Espagne
NL|Pays-Bas|Hollande
BE|Belgique
LU|Luxembourg
IE|Irlande
DK|Danemark
SE|Suède
NO|Norvège
FI|Finlande
AT|Autriche
PL|Pologne
PT|Portugal
GR|Grèce
CY|Chypre
MT|Malte
RU|Russie
TR|Turquie
IL|Israël
LB|Liban
MA|Maroc
TN|Tunisie
DZ|Algérie
EG|Égypte
ZA|Afrique du Sud
JP|Japon
CN|Chine
KR|Corée du Sud|Corée
IN|Inde
SG|Singapour
HK|Hong Kong
AU|Australie
NZ|Nouvelle-Zélande
MX|Mexique
BR|Brésil
AR|Argentine
CL|Chili
CO|Colombie
PE|Pérou
HT|Haïti
JM|Jamaïque
BB|Barbade
BS|Bahamas
BM|Bermudes
KY|Îles Caïmans|Îles Cayman|Caïmans
VG|Îles Vierges britanniques
PA|Panama
AE|Émirats arabes unis
SA|Arabie saoudite
LI|Liechtenstein
MC|Monaco
JE|Jersey
GG|Guernesey
IM|Île de Man
FR|France
CA|Canada
"""
FR_NAMES = {}
for _line in _TABLE_FR.strip().splitlines():
    _code, *_names = _line.split("|")
    for _name in _names:
        FR_NAMES[_norm(_name)] = _code


def french_country(text) -> str | None:
    """'ÉTATS-UNIS' -> 'US', 'Royaume-Uni' -> 'GB'; an English name or a two-letter code works too. None otherwise."""
    return FR_NAMES.get(_norm(text)) or country_code(text)
