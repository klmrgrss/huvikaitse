#!/usr/bin/env python3
"""
EEEL Riigihangete registri (RHR) avaandmete seireskript (2021 – tänane päev).
Toetab mõlemat RHR XML formaati:
- 2021–2023 algus: TED_ESENDERS (R2.0.9: F02/F05/F12/F21/F22)
- alates 2023 kevad: EL eForms UBL XML (ContractNotice)

Uuendab:
1. Avalik seiretöölaud: `Veeb/Pikk vaade 2035 — seiretöölaud.md`
   (sektsioon `## Avalikud ehitus- ja projekteerimishanked (RHR seire)` sh 2021–2026 aegrida + suurtellijad + mõõdik #9)
2. Sisemine radar (`veeb: "sisemine"`): `Sisendid/RHR suurhangete seire.md`
"""
import collections
from concurrent.futures import ThreadPoolExecutor
import datetime
import json
import os
import re
import statistics
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

VAULT_DIR = os.environ.get("EEEL_VAULT_DIR", "/root/projects/eeel-obsidian")
CACHE_DIR = os.environ.get("EEEL_RHR_CACHE", "/root/projects/huvikaitse/.cache/rhr")
BASE_URL = "https://riigihanked.riik.ee/rhr/api/public/v1/opendata"
START_YEAR = 2021

NS = {
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
    "efac": "http://data.europa.eu/p27/eforms-ubl-extension-aggregate-components/1",
    "efbc": "http://data.europa.eu/p27/eforms-ubl-extension-basic-components/1",
}

PUBLIC_BUYER_TYPES = {
    "cga", "la", "ra", "body-pl", "body-pl-la", "body-pl-cga", "body-pl-ra",
    "pub-undert", "pub-undert-cga", "pub-undert-la", "pub-undert-ra",
    "def-cont", "spec-rights", "grp-p-aut",
}

COLLAB_PROCS = {"neg-w-call", "comp-dial", "innovation"}
LEGACY_NOTICE_FORMS = {"F02_2014", "F05_2014", "F12_2014", "F21_2014", "F22_2014"}
LEGACY_COLLAB_PROCS = {"PT_COMPETITIVE_NEGOTIATION", "PT_COMPETITIVE_DIALOGUE", "PT_INNOVATION_PARTNERSHIP"}


def txt(el) -> str:
    return el.text.strip() if el is not None and el.text else ""


def strip_ns(tag: str) -> str:
    return tag.split("}")[-1]


def fetch_month_xml(kind: str, year: int, month: int, force_refresh: bool = False) -> bytes | None:
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache_file = os.path.join(CACHE_DIR, f"{kind}_{year}_{month:02d}.xml")
    today = datetime.date.today()
    is_recent = (year == today.year and month >= today.month - 1)
    if os.path.isfile(cache_file) and not force_refresh and not is_recent:
        return open(cache_file, "rb").read()

    url = f"{BASE_URL}/{kind}/{year}/month/{month}/xml"
    req = urllib.request.Request(url, headers={"User-Agent": "EEEL-RHR-Monitor/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
        if raw and b"<OPEN-DATA>" in raw[:400]:
            with open(cache_file, "wb") as f:
                f.write(raw)
            return raw
    except urllib.error.HTTPError as e:
        if e.code in (404, 412):
            return None
        print(f"WARN {kind} {year}-{month:02d}: HTTP {e.code}", file=sys.stderr)
    except Exception as e:
        print(f"WARN {kind} {year}-{month:02d}: {e}", file=sys.stderr)
        if os.path.isfile(cache_file):
            return open(cache_file, "rb").read()
    return None


def normalize_major_buyer(buyer: str) -> str:
    b = buyer.lower()
    if "riigi kinnisvara" in b:
        return "Riigi Kinnisvara AS (RKAS)"
    if "kaitseinvesteeringute keskus" in b:
        return "Riigi Kaitseinvesteeringute Keskus (RKIK)"
    if "transpordiamet" in b or "maanteeamet" in b:
        return "Transpordiamet"
    if "rail baltic estonia" in b:
        return "Rail Baltic Estonia OÜ"
    if "tallinna " in b or b.startswith("tallinna") or b == "tallinn":
        if not any(x in b for x in ["sadam", "lennujaam", "vesi", "tehnikaülikool", "ülikool", "tehnikakõrgkool", "keskhaigla", "lastehaigla"]):
            return "Tallinna linn (ametid)"
    if "tartu linnavalitsus" in b or "tartu linn" in b:
        return "Tartu linn"
    return "Muud avalikud hankijad"


def parse_legacy_ted_node(node, year: int, month: int):
    """Parse a legacy R2.0.9 TED_ESENDERS notice (2021–early 2023)."""
    form_el = None
    form_name = ""
    for el in node.iter():
        t = strip_ns(el.tag)
        if t.startswith("F") and "_2014" in t:
            form_el = el
            form_name = t
            break
    if form_el is None or form_name not in LEGACY_NOTICE_FORMS:
        return None

    # Find main CPV inside OBJECT_CONTRACT/CPV_MAIN
    main_cpv = ""
    buyer = ""
    ca_type = ""
    ref_num = ""
    title = ""
    desc = ""
    val = 0.0
    lot_vals = []
    crit_types = set()
    quality_weight = 0.0
    proc = "open"
    issue_date = f"{year}-{month:02d}-01"

    for el in form_el.iter():
        t = strip_ns(el.tag)
        if t == "OFFICIALNAME" and not buyer:
            buyer = txt(el)
        elif t == "CA_TYPE" and not ca_type:
            ca_type = el.attrib.get("VALUE", "")
        elif t == "REFERENCE_NUMBER" and not ref_num:
            ref_num = txt(el)
        elif t == "CPV_MAIN" and not main_cpv:
            for ch in el:
                if strip_ns(ch.tag) == "CPV_CODE":
                    main_cpv = ch.attrib.get("CODE", "")
                    break
        elif t == "TITLE" and not title:
            title = " ".join(txt(p) for p in el if txt(p)) or txt(el)
        elif t == "SHORT_DESCR" and not desc:
            desc = " ".join(txt(p) for p in el if txt(p)) or txt(el)
        elif t == "VAL_ESTIMATED_TOTAL" and val == 0.0:
            try:
                val = float(txt(el).replace(" ", "").replace(",", "."))
            except ValueError:
                pass
        elif t == "VAL_OBJECT":
            try:
                lot_vals.append(float(txt(el).replace(" ", "").replace(",", ".")))
            except ValueError:
                pass
        elif t == "DATE_DISPATCH_NOTICE":
            d = txt(el)[:10]
            if len(d) == 10:
                issue_date = d
        elif t == "AC":
            for ch in el:
                ct = strip_ns(ch.tag)
                if ct == "AC_PRICE":
                    crit_types.add("price")
                elif ct == "AC_QUALITY":
                    crit_types.add("quality")
                    for sub in ch:
                        if strip_ns(sub.tag) == "AC_WEIGHTING":
                            try:
                                quality_weight += float(re.sub(r"[^0-9.]", "", txt(sub)) or 0)
                            except ValueError:
                                pass
                elif ct == "AC_COST":
                    crit_types.add("cost")
        elif t.startswith("PT_"):
            if t == "PT_COMPETITIVE_NEGOTIATION":
                proc = "neg-w-call"
            elif t == "PT_COMPETITIVE_DIALOGUE":
                proc = "comp-dial"
            elif t == "PT_INNOVATION_PARTNERSHIP":
                proc = "innovation"
            elif t == "PT_RESTRICTED":
                proc = "restricted"
            elif t == "PT_OPEN":
                proc = "open"

    if not main_cpv:
        return None
    is_45 = main_cpv.startswith("45")
    is_71 = main_cpv.startswith("71")
    if not (is_45 or is_71):
        return None

    # Exclude private grant recipients / korteriühistud
    if ca_type == "NON_PROCURER_BENEFICIARY" or "korteriühistu" in buyer.lower():
        return None

    if val == 0.0 and lot_vals:
        val = sum(lot_vals)

    # Design contests (F12) are inherently quality-based
    if form_name == "F12_2014":
        crit_types.add("quality")

    if not crit_types:
        return None

    is_value_based = ("quality" in crit_types) or ("cost" in crit_types)
    low_text = f"{title} {desc}".lower()
    has_collab_kw = any(k in low_text for k in ["allians", "kaheetapil", "koostööhange", "koostööleping"])
    is_collab = (proc in COLLAB_PROCS) or has_collab_kw

    folder_id = ref_num or txt(node.find(".//{http://publications.europa.eu/resource/schema/ted/R2.0.9/reception}NOTICE_UUID")) or f"{year}-{month}-{title[:30]}"
    rhr_ref = ref_num if ref_num and ref_num[0].isdigit() else ""

    return {
        "folderId": folder_id,
        "rhrRef": rhr_ref,
        "year": year,
        "month": month,
        "issueDate": issue_date,
        "cpvGroup": "45" if is_45 else "71",
        "cpv": main_cpv,
        "buyer": buyer,
        "majorBuyer": normalize_major_buyer(buyer),
        "buyerType": ca_type or "utilities",
        "title": title,
        "desc": desc[:400],
        "proc": proc,
        "val": val,
        "critTypes": sorted(crit_types),
        "isValueBased": is_value_based,
        "qualityWeight": min(100.0, quality_weight),
        "isCollab": is_collab,
        "hasAllianss": "allians" in low_text,
    }


def parse_eforms_node(n, year: int, month: int):
    """Parse a new eForms UBL XML ContractNotice (2023–2026)."""
    tag = strip_ns(n.tag)
    if tag not in ("ContractNotice", "PriorInformationNotice"):
        return None
    if tag == "PriorInformationNotice" and n.find(".//cac:AwardingTerms", NS) is None:
        return None

    cpvs = [
        txt(el)
        for el in n.findall(".//cac:MainCommodityClassification/cbc:ItemClassificationCode", NS)
        if txt(el)
    ]
    if not cpvs:
        return None
    main_cpv = cpvs[0]
    is_45 = main_cpv.startswith("45")
    is_71 = main_cpv.startswith("71")
    if not (is_45 or is_71):
        return None

    buyer_type = txt(n.find(".//cac:ContractingParty/cac:ContractingPartyType/cbc:PartyTypeCode", NS)).lower()
    buyer = txt(n.find(".//efac:Organizations/efac:Organization/efac:Company/cac:PartyName/cbc:Name", NS))
    if buyer_type not in PUBLIC_BUYER_TYPES:
        return None
    if "korteriühistu" in buyer.lower():
        return None

    folder_id = txt(n.find("./cbc:ContractFolderID", NS)) or txt(n.find("./cbc:ID", NS))
    proj_id = txt(n.find("./cac:ProcurementProject/cbc:ID", NS))
    rhr_ref = proj_id.split("-")[0] if proj_id and proj_id[0].isdigit() else ""
    title = txt(n.find("./cac:ProcurementProject/cbc:Name", NS))
    desc = txt(n.find("./cac:ProcurementProject/cbc:Description", NS))
    proc = txt(n.find("./cac:TenderingProcess/cbc:ProcedureCode", NS)) or "other"
    issue_date = txt(n.find("./cbc:IssueDate", NS))[:10] or f"{year}-{month:02d}-01"

    val = 0.0
    val_str = txt(n.find("./cac:ProcurementProject/cac:RequestedTenderTotal/cbc:EstimatedOverallContractAmount", NS))
    if val_str:
        try:
            val = float(val_str)
        except ValueError:
            val = 0.0
    if val == 0.0:
        lot_vals = []
        for lv in n.findall(".//cac:ProcurementProjectLot/cac:ProcurementProject/cac:RequestedTenderTotal/cbc:EstimatedOverallContractAmount", NS):
            try:
                lot_vals.append(float(txt(lv)))
            except ValueError:
                pass
        if lot_vals:
            val = sum(lot_vals)

    crit_types = set()
    quality_weight = 0.0
    for ac in n.findall(".//cac:AwardingTerms/cac:AwardingCriterion/cac:SubordinateAwardingCriterion", NS):
        ct = txt(ac.find("cbc:AwardingCriterionTypeCode", NS)).lower()
        if not ct:
            continue
        crit_types.add(ct)
        w_str = txt(ac.find(".//efbc:ParameterNumeric", NS))
        try:
            w = float(w_str) if w_str else 0.0
        except ValueError:
            w = 0.0
        if ct in ("quality", "cost"):
            quality_weight += w
    if not crit_types:
        for ac in n.findall(".//cac:AwardingTerms/cac:AwardingCriterion", NS):
            ct = txt(ac.find("cbc:AwardingCriterionTypeCode", NS)).lower()
            if ct:
                crit_types.add(ct)

    if not crit_types:
        return None

    is_value_based = ("quality" in crit_types) or ("cost" in crit_types)
    low_text = f"{title} {desc}".lower()
    has_collab_kw = any(k in low_text for k in ["allians", "kaheetapil", "koostööhange", "koostööleping"])
    is_collab = (proc in COLLAB_PROCS) or has_collab_kw

    return {
        "folderId": folder_id,
        "rhrRef": rhr_ref,
        "year": year,
        "month": month,
        "issueDate": issue_date,
        "cpvGroup": "45" if is_45 else "71",
        "cpv": main_cpv,
        "buyer": buyer,
        "majorBuyer": normalize_major_buyer(buyer),
        "buyerType": buyer_type,
        "title": title,
        "desc": desc[:400],
        "proc": proc,
        "val": val,
        "critTypes": sorted(crit_types),
        "isValueBased": is_value_based,
        "qualityWeight": min(100.0, quality_weight),
        "isCollab": is_collab,
        "hasAllianss": "allians" in low_text,
    }


def parse_notices_year(year: int, max_month: int):
    """Fetch months in parallel, parse both legacy TED and eForms XML, deduplicate per year."""
    with ThreadPoolExecutor(max_workers=6) as ex:
        raw_months = list(ex.map(lambda m: (m, fetch_month_xml("notice", year, m)), range(1, max_month + 1)))

    by_folder = {}
    months_loaded = []
    for m, raw in raw_months:
        if not raw:
            continue
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            continue
        months_loaded.append(m)
        for n in root:
            t = strip_ns(n.tag)
            if t == "TED_ESENDERS":
                rec = parse_legacy_ted_node(n, year, m)
            else:
                rec = parse_eforms_node(n, year, m)
            if not rec:
                continue
            prev = by_folder.get(rec["folderId"])
            if prev and prev["issueDate"] > rec["issueDate"]:
                continue
            by_folder[rec["folderId"]] = rec

    return list(by_folder.values()), months_loaded


def parse_awards_competition(year: int, max_month: int):
    with ThreadPoolExecutor(max_workers=6) as ex:
        raw_months = list(ex.map(lambda m: (m, fetch_month_xml("notice_award", year, m)), range(1, max_month + 1)))

    tenders_45 = []
    tenders_71 = []
    for _, raw in raw_months:
        if not raw:
            continue
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            continue
        for n in root:
            if strip_ns(n.tag) == "TED_ESENDERS":
                continue
            cpvs = [
                txt(el)
                for el in n.findall(".//cac:MainCommodityClassification/cbc:ItemClassificationCode", NS)
                if txt(el)
            ]
            if not cpvs:
                continue
            buyer_type = txt(n.find(".//cac:ContractingParty/cac:ContractingPartyType/cbc:PartyTypeCode", NS)).lower()
            if buyer_type not in PUBLIC_BUYER_TYPES:
                continue
            cnt_el = n.find(".//efac:ReceivedSubmissionsStatistics/efbc:StatisticsNumeric", NS)
            if cnt_el is None or not txt(cnt_el).isdigit():
                continue
            cnt = int(txt(cnt_el))
            if cnt <= 0 or cnt > 100:
                continue
            if cpvs[0].startswith("45"):
                tenders_45.append(cnt)
            elif cpvs[0].startswith("71"):
                tenders_71.append(cnt)
    return {
        "n45": len(tenders_45),
        "avg45": round(statistics.mean(tenders_45), 1) if tenders_45 else 0.0,
        "med45": round(statistics.median(tenders_45), 1) if tenders_45 else 0.0,
        "n71": len(tenders_71),
        "avg71": round(statistics.mean(tenders_71), 1) if tenders_71 else 0.0,
    }


def summarize_group(items):
    total = len(items)
    vb = sum(1 for x in items if x["isValueBased"])
    po = total - vb
    collab = sum(1 for x in items if x["isCollab"])
    allianss = sum(1 for x in items if x["hasAllianss"])
    total_val = sum(x["val"] for x in items)
    vb_val = sum(x["val"] for x in items if x["isValueBased"])
    return {
        "total": total,
        "priceOnly": po,
        "valueBased": vb,
        "priceOnlyPct": round((po / total) * 100.0, 1) if total else 0.0,
        "valueBasedPct": round((vb / total) * 100.0, 1) if total else 0.0,
        "collab": collab,
        "allianss": allianss,
        "totalValMln": round(total_val / 1e6, 1),
        "vbValMln": round(vb_val / 1e6, 1),
        "vbValPct": round((vb_val / total_val) * 100.0, 1) if total_val else 0.0,
    }


def fmt_et(num: float, decimals: int = 1) -> str:
    return f"{num:.{decimals}f}".replace(".", ",")


def build_risk_flags(item):
    low = f"{item['title']} {item['desc']}".lower()
    flags = []
    if not item["isValueBased"]:
        flags.append("100% hind")
    else:
        if item["qualityWeight"] > 0:
            flags.append(f"Väärtuspõhine (kvaliteet {int(round(item['qualityWeight']))}%)")
        else:
            flags.append("Väärtuspõhine")

    if any(k in low for k in ["rekonstrueer", "renoveer", "ümberehit", "restaureer", "muinsus"]):
        flags.append("Renoveerimine / varjatud risk")
    if any(k in low for k in ["projekteerimis-ehitus", "projekteerimine ja ehit", "projekteeri ja ehita", "projekteerimis- ja ehitus"]):
        flags.append("Projekteerimis-ehitus")
    if any(k in low for k in ["kool", "gümnaasium", "lasteaed", "haigla", "kliinik", "kriisi", "kaitse", "sadam", "sild", "raudtee", "terminal"]):
        flags.append("Kõrge keerukus / avalik objekt")
    if item["isCollab"]:
        flags.append(f"Koostöine ({item['proc']})")
    return flags


def update_public_dashboard_md(yearly_stats: list, buyers_cur, comp_cur, period_label_cur: str):
    path = os.path.join(VAULT_DIR, "Veeb", "Pikk vaade 2035 — seiretöölaud.md")
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()

    cur = yearly_stats[-1]
    prev = yearly_stats[-2] if len(yearly_stats) >= 2 else cur
    first = yearly_stats[0]
    c45 = cur["c45"]
    c45_1m = cur["c45_1m"]
    c45_5m = cur["c45_5m"]
    c71 = cur["c71"]

    today_str = datetime.date.today().strftime("%Y-%m-%d")

    section_md = f"""## Avalikud ehitus- ja projekteerimishanked (RHR seire)

Kolmanda suure sammu (avalik sektor targa tellijana) tegelikku seisu mõõdab otse Riigihangete registri (RHR) avaandmetest arvutatud väärtuspõhiste ja koostöiste hangete osakaal alates kokkuleppe allkirjastamise aastast (**{START_YEAR}–{cur['year']}**, jooksev aasta **{period_label_cur}**). Arvestatud on avaliku sektori hankijaid; korteriühistute ja erasektori toetushanked on välja jäetud.

| Kategooria ({period_label_cur}) | Hankeid | Väärtuspõhiseid (%) | Madalaim hind (%) | Võrdlus ja detail ({first['year']} → {cur['year']}) |
|---|---:|---:|---:|---|
| Ehitustööd kokku (CPV 45) | {c45['total']} | {fmt_et(c45['valueBasedPct'])}% | {fmt_et(c45['priceOnlyPct'])}% | Väärtuspõhiseid {c45['valueBased']} tk ({fmt_et(c45['vbValPct'])}% eeldatavast mahust; {first['year']}: {fmt_et(first['c45']['valueBasedPct'])}%) |
| Suured ehitushanked ≥ 1 M€ (CPV 45) | {c45_1m['total']} | {fmt_et(c45_1m['valueBasedPct'])}% | {fmt_et(c45_1m['priceOnlyPct'])}% | Väärtuspõhiseid {c45_1m['valueBased']} tk · koostöiseid menetlusi {c45_1m['collab']} tk ({first['year']}: {fmt_et(first['c45_1m']['valueBasedPct'])}%) |
| Suurprojektid ≥ 5 M€ (CPV 45) | {c45_5m['total']} | {fmt_et(c45_5m['valueBasedPct'])}% | {fmt_et(c45_5m['priceOnlyPct'])}% | Väärtuspõhiseid {c45_5m['valueBased']} tk ({fmt_et(c45_5m['vbValMln'])} / {fmt_et(c45_5m['totalValMln'])} M€) · koostöiseid {c45_5m['collab']} tk |
| Projekteerimine ja arhitektuur (CPV 71) | {c71['total']} | {fmt_et(c71['valueBasedPct'])}% | {fmt_et(c71['priceOnlyPct'])}% | Väärtuspõhiseid {c71['valueBased']} tk (sh ideekonkursid; {first['year']}: {fmt_et(first['c71']['valueBasedPct'])}%) |

### Aastane trend {START_YEAR}–{cur['year']} (väärtuspõhiste hangete osakaal)

| Aasta | Ehitus (CPV 45) | Ehitus ≥ 1 M€ | Ehitus ≥ 5 M€ | Ehituse rahaline maht | Projekteerimine (CPV 71) | Koostöiseid ≥ 1 M€ |
|---|---:|---:|---:|---:|---:|---:|
"""
    for ys in yearly_stats:
        lbl = ys["label"]
        section_md += (
            f"| {lbl} | {fmt_et(ys['c45']['valueBasedPct'])}% ({ys['c45']['total']}) "
            f"| {fmt_et(ys['c45_1m']['valueBasedPct'])}% ({ys['c45_1m']['total']}) "
            f"| {fmt_et(ys['c45_5m']['valueBasedPct'])}% ({ys['c45_5m']['total']}) "
            f"| {fmt_et(ys['c45']['vbValPct'])}% "
            f"| {fmt_et(ys['c71']['valueBasedPct'])}% ({ys['c71']['total']}) "
            f"| {ys['c45_1m']['collab']} tk |\n"
        )

    section_md += f"""
### Suurtellijate võrdlus ({period_label_cur}, CPV 45 + 71)

| Hankija | Hankeid | Väärtuspõhiseid | Osakaal | Koostöiseid menetlusi |
|---|---:|---:|---:|---:|
"""
    for bname, bs in buyers_cur:
        section_md += f"| {bname} | {bs['total']} | {bs['valueBased']} | {fmt_et(bs['valueBasedPct'])}% | {bs['collab']} |\n"

    section_md += f"""
### Metoodika ja allikad

- **Allikas:** Riigihangete registri (RHR) avalikud XML avaandmed (`riigihanked.riik.ee`, periood {START_YEAR}–{cur['year']}, uuendatud {today_str}). Aastatel 2021–2023 algus on aluseks RHR TED XML (`R2.0.9`), alates 2023. a kevadest EL eForms UBL XML; mõlemas formaadis on välistatud korteriühistud ja erasektori toetushanked (`NON_PROCURER_BENEFICIARY` / mitte-avalik hankija) ning iga hange on arvestatud üks kord.
- **Väärtuspõhine vs madalaim hind:** väärtuspõhiseks loetakse hanked, kus hindamiskriteeriumides on lisaks hinnale (või selle asemel) kvaliteedi- või elukaarekulu kriteerium (`quality` / `cost`) või tegemist on arhitektuurse ideekonkursiga (`F12`).
- **Koostöine menetlus:** konkurentsipõhine läbirääkimistega menetlus, võistlev dialoog, innovatsioonipartnerlus või allianss-/kaheetapiline hange. Lepingu sõlmimise teadete (`notice_award`) põhjal oli {cur['year']}. a ehitushangetel keskmiselt **{fmt_et(comp_cur['avg45'])}** (mediaan {fmt_et(comp_cur['med45'])}) pakkujat.
- **Mida avaandmed ei näita:** RHR XML ei kajasta kvaliteedikriteeriumide sisulist taset ega tellija tegelikku kaasatust eeltöös ja alternatiivide otsimisel (vt mudelivaliku põhimõtteid kaardil [[Väärtuspõhised hanked]]).
"""

    rhr_re = re.compile(
        r"## Avalikud ehitus- ja projekteerimishanked \(RHR seire\)[\s\S]*?(?=\n## )",
        flags=re.M,
    )
    if rhr_re.search(text):
        text = rhr_re.sub(section_md.strip() + "\n", text)
    else:
        text = text.replace(
            "\n## Tegevuste täitmise ülevaade",
            "\n" + section_md.strip() + "\n\n## Tegevuste täitmise ülevaade",
            1,
        )

    kpi9_re = re.compile(r"^\| \*\*9\*\* \|[^\n]+$", flags=re.M)
    kpi9_new = (
        f"| **9** | **Madalaima hinna kriteeriumiga ehitus- ja projekteerimishangete osakaal** (% hangete arvust ja mahust) "
        f"| **Samm 3 (`3.4`)** "
        f"| Ehitus (CPV 45): {fmt_et(first['c45']['priceOnlyPct'])}% ({first['year']}) → {fmt_et(c45['priceOnlyPct'])}% ({period_label_cur}); ≥1 M€: {fmt_et(first['c45_1m']['priceOnlyPct'])}% → {fmt_et(c45_1m['priceOnlyPct'])}% "
        f"| **≤ 50% (2030)** *(vrd Soome 54%)* | Riigihangete register (RHR XML avaandmed 2021–2026) | Kvartaalne |"
    )
    if kpi9_re.search(text):
        text = kpi9_re.sub(kpi9_new, text)

    text = re.sub(r"^uuendatud:\s*.*$", f"uuendatud: {today_str}", text, count=1, flags=re.M)

    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"Updated public dashboard: {path}")


def write_internal_radar_md(items_cur, period_label_cur: str):
    path = os.path.join(VAULT_DIR, "Sisendid", "RHR suurhangete seire.md")
    today_str = datetime.date.today().strftime("%Y-%m-%d")

    large_45 = [
        x for x in items_cur
        if x["cpvGroup"] == "45" and (x["val"] >= 2_000_000 or x["hasAllianss"] or (x["isCollab"] and x["val"] >= 500_000))
    ]
    large_71 = [
        x for x in items_cur
        if x["cpvGroup"] == "71" and x["val"] >= 200_000
    ]
    large_45.sort(key=lambda x: (x["issueDate"], x["val"]), reverse=True)
    large_71.sort(key=lambda x: (x["issueDate"], x["val"]), reverse=True)

    flagged_45 = [
        x for x in large_45
        if not x["isValueBased"] and (
            x["val"] >= 5_000_000
            or any(k in f"{x['title']} {x['desc']}".lower() for k in ["rekonstrueer", "renoveer", "projekteerimis-ehitus", "projekteerimine ja ehit", "muinsus", "haigla", "kool"])
        )
    ]

    lines = [
        "---",
        "tyyp: sisend",
        "toogrupp: \"[[Hea tava ja kvaliteet]]\"",
        "teemad:",
        "  - \"[[Väärtuspõhised hanked]]\"",
        "  - \"[[Hanketingimused ja konkurents]]\"",
        "  - \"[[Ehituse pikk vaade 2035 (kokkulepe ja seire)]]\"",
        f"uuendatud: {today_str}",
        'veeb: "sisemine"',
        "tags:",
        "  - rhr-seire",
        "  - sisemine",
        "  - hanked",
        "---",
        "",
        "# RHR suurhangete seire (sisemine radar)",
        "",
        "← [[00 Avaleht]] · [[Hea tava ja kvaliteet]] · [[Väärtuspõhised hanked]]",
        "",
        "> [!info] Automaatne RHR avaandmete radar (ainult sisekasutuseks)",
        f"> Periood: **{period_label_cur}** · Uuendatud: **{today_str}**. Sõelub RHR eForms XML avaandmetest välja avaliku sektori suuremad ehitushanked (`CPV 45 ≥ 2 M€`) ja projekteerimishanked (`CPV 71 ≥ 200 k€`), et *Hea tava* töörühm näeks aegsasti võimalikke mudeli-ebakõlasid ja häid koostöönäiteid.",
        "",
        f"## 1. Tähelepanu vajavad suurhanked — 100% madalaim hind keerukal või ≥ 5 M€ objektil ({len(flagged_45)} tk)",
        "",
        "| Kuupäev | RHR viitenr | Hankija | Hanke nimetus | Maht (M€) | Menetlus | Seirelipud |",
        "|---|---|---|---|---:|---|---|",
    ]
    for x in flagged_45[:35]:
        ref_link = f"[{x['rhrRef']}](https://riigihanked.riik.ee/rhr-web/#/procurement/{x['rhrRef']}/general-info)" if x["rhrRef"] else "—"
        flags = " · ".join(build_risk_flags(x))
        title_clean = x["title"].replace("|", "/")[:95]
        buyer_clean = x["buyer"].replace("|", "/")[:42]
        val_disp = fmt_et(x["val"] / 1e6, 2) if x["val"] else "—"
        lines.append(f"| {x['issueDate']} | {ref_link} | {buyer_clean} | {title_clean} | {val_disp} | `{x['proc']}` | {flags} |")

    collab_good = [x for x in items_cur if x["cpvGroup"] == "45" and (x["isValueBased"] or x["isCollab"]) and (x["val"] >= 500_000 or x["hasAllianss"])]
    collab_good.sort(key=lambda x: (x["val"], x["issueDate"]), reverse=True)
    lines += [
        "",
        f"## 2. Eeskujulikud / väärtuspõhised ja koostöised ehitushanked ≥ 0,5 M€ ({len(collab_good)} tk)",
        "",
        "| Kuupäev | RHR viitenr | Hankija | Hanke nimetus | Maht (M€) | Menetlus | Tunnused |",
        "|---|---|---|---|---:|---|---|",
    ]
    for x in collab_good[:30]:
        ref_link = f"[{x['rhrRef']}](https://riigihanked.riik.ee/rhr-web/#/procurement/{x['rhrRef']}/general-info)" if x["rhrRef"] else "—"
        flags = " · ".join(build_risk_flags(x))
        title_clean = x["title"].replace("|", "/")[:95]
        buyer_clean = x["buyer"].replace("|", "/")[:42]
        val_disp = fmt_et(x["val"] / 1e6, 2) if x["val"] else "—"
        lines.append(f"| {x['issueDate']} | {ref_link} | {buyer_clean} | {title_clean} | {val_disp} | `{x['proc']}` | {flags} |")

    lines += [
        "",
        f"## 3. Suuremad projekteerimishanked CPV 71 ≥ 200 k€ ({len(large_71)} tk)",
        "",
        "| Kuupäev | RHR viitenr | Hankija | Hanke nimetus | Maht (k€) | Menetlus | Hindamine |",
        "|---|---|---|---|---:|---|---|",
    ]
    for x in large_71[:30]:
        ref_link = f"[{x['rhrRef']}](https://riigihanked.riik.ee/rhr-web/#/procurement/{x['rhrRef']}/general-info)" if x["rhrRef"] else "—"
        flags = " · ".join(build_risk_flags(x))
        title_clean = x["title"].replace("|", "/")[:95]
        buyer_clean = x["buyer"].replace("|", "/")[:42]
        val_disp = f"{int(round(x['val'] / 1e3))}" if x["val"] else "—"
        lines.append(f"| {x['issueDate']} | {ref_link} | {buyer_clean} | {title_clean} | {val_disp} | `{x['proc']}` | {flags} |")

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"Updated internal radar: {path} (flagged_45={len(flagged_45)}, collab_good={len(collab_good)}, large_71={len(large_71)})")


def main():
    today = datetime.date.today()
    cur_year = today.year

    def pack_stats(items, year, label):
        c45 = [x for x in items if x["cpvGroup"] == "45"]
        c71 = [x for x in items if x["cpvGroup"] == "71"]
        return {
            "year": year,
            "label": label,
            "c45": summarize_group(c45),
            "c45_1m": summarize_group([x for x in c45 if x["val"] >= 1_000_000]),
            "c45_5m": summarize_group([x for x in c45 if x["val"] >= 5_000_000]),
            "c71": summarize_group(c71),
        }

    yearly_stats = []
    items_cur = []
    period_label_cur = str(cur_year)

    for y in range(START_YEAR, cur_year + 1):
        max_m = today.month if y == cur_year else 12
        print(f"Processing RHR notices {y} (01-{max_m:02d})...")
        items, months_loaded = parse_notices_year(y, max_m)
        last_m = max(months_loaded) if months_loaded else max_m
        lbl = f"01–{last_m:02d}.{y}" if (y == cur_year and last_m < 12) else str(y)
        st = pack_stats(items, y, lbl)
        yearly_stats.append(st)
        print(
            f"  {lbl:10s} (months={len(months_loaded):2d}): "
            f"CPV45={st['c45']['total']:4d} (vb={st['c45']['valueBasedPct']:4.1f}%, val_vb={st['c45']['vbValPct']:4.1f}%) | "
            f">=1M={st['c45_1m']['total']:3d} (vb={st['c45_1m']['valueBasedPct']:4.1f}%, collab={st['c45_1m']['collab']:2d}) | "
            f">=5M={st['c45_5m']['total']:2d} (vb={st['c45_5m']['valueBasedPct']:4.1f}%) | "
            f"CPV71={st['c71']['total']:3d} (vb={st['c71']['valueBasedPct']:4.1f}%)"
        )
        if y == cur_year:
            items_cur = items
            period_label_cur = lbl

    comp_cur = parse_awards_competition(cur_year, today.month)

    buyer_order = [
        "Riigi Kinnisvara AS (RKAS)",
        "Riigi Kaitseinvesteeringute Keskus (RKIK)",
        "Transpordiamet",
        "Rail Baltic Estonia OÜ",
        "Tallinna linn (ametid)",
        "Tartu linn",
        "Muud avalikud hankijad",
    ]
    by_buyer = collections.defaultdict(list)
    for x in items_cur:
        by_buyer[x["majorBuyer"]].append(x)
    buyers_rows = [(b, summarize_group(by_buyer[b])) for b in buyer_order if by_buyer[b]]

    update_public_dashboard_md(yearly_stats, buyers_rows, comp_cur, period_label_cur)
    write_internal_radar_md(items_cur, period_label_cur)


if __name__ == "__main__":
    main()
