#!/usr/bin/env python3
"""
EEEL Riigihangete registri (RHR) avaandmete seireskript.
Loeb avalikust RHR eForms XML masinliidesest kuupõhised hanketeated (`notice`)
ja lepinguteated (`notice_award`), arvutab avaliku sektori ehitus- (CPV 45*)
ja projekteerimishangete (CPV 71*) väärtuspõhisuse ning suurtellijate statistika.

Uuendab:
1. Avalik seiretöölaud: `Veeb/Pikk vaade 2035 — seiretöölaud.md` (sektsioon `## Avalikud ehitus- ja projekteerimishanked (RHR seire)` ja mõõdik #9)
2. Sisemine radar (`veeb: "sisemine"`): `Sisendid/RHR suurhangete seire.md`
"""
import collections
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


def txt(el) -> str:
    return el.text.strip() if el is not None and el.text else ""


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
        if e.code == 404:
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
    if "transpordiamet" in b:
        return "Transpordiamet"
    if "rail baltic estonia" in b:
        return "Rail Baltic Estonia OÜ"
    if "tallinna " in b or b.startswith("tallinna") or "tallinn" == b:
        if "sadam" not in b and "lennujaam" not in b and "vesi" not in b and "tehnikaülikool" not in b and "ülikool" not in b and "tehnikakõrgkool" not in b and "keskhaigla" not in b and "lastehaigla" not in b:
            return "Tallinna linn (ametid)"
    if "tartu linnavalitsus" in b or "tartu linn" in b:
        return "Tartu linn"
    return "Muud avalikud hankijad"


def parse_notices_year(year: int, max_month: int):
    """Return deduplicated dict[folder_id] -> record for public-sector CPV 45* & 71* notices."""
    by_folder = {}
    months_loaded = []
    for m in range(1, max_month + 1):
        raw = fetch_month_xml("notice", year, m)
        if not raw:
            continue
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            continue
        months_loaded.append(m)
        for n in root:
            tag = n.tag.split("}")[-1]
            if tag not in ("ContractNotice", "PriorInformationNotice"):
                continue
            if tag == "PriorInformationNotice":
                # Include PIN only if it actually calls for competition (has ProcedureCode & AwardingTerms)
                if n.find(".//cac:AwardingTerms", NS) is None:
                    continue

            cpvs = [
                txt(el)
                for el in n.findall(".//cac:MainCommodityClassification/cbc:ItemClassificationCode", NS)
                if txt(el)
            ]
            if not cpvs:
                continue
            main_cpv = cpvs[0]
            is_45 = main_cpv.startswith("45")
            is_71 = main_cpv.startswith("71")
            if not (is_45 or is_71):
                continue

            buyer_type = txt(n.find(".//cac:ContractingParty/cac:ContractingPartyType/cbc:PartyTypeCode", NS)).lower()
            buyer = txt(n.find(".//efac:Organizations/efac:Organization/efac:Company/cac:PartyName/cbc:Name", NS))
            # Exclude private subsidized entities (korteriühistud, OÜ/AS without public buyer type)
            if buyer_type not in PUBLIC_BUYER_TYPES:
                continue
            if "korteriühistu" in buyer.lower():
                continue

            folder_id = txt(n.find("./cbc:ContractFolderID", NS)) or txt(n.find("./cbc:ID", NS))
            proj_id = txt(n.find("./cac:ProcurementProject/cbc:ID", NS))
            rhr_ref = proj_id.split("-")[0] if proj_id and proj_id[0].isdigit() else ""
            title = txt(n.find("./cac:ProcurementProject/cbc:Name", NS))
            desc = txt(n.find("./cac:ProcurementProject/cbc:Description", NS))
            proc = txt(n.find("./cac:TenderingProcess/cbc:ProcedureCode", NS)) or "other"
            issue_date = txt(n.find("./cbc:IssueDate", NS))[:10]

            # Estimated value: top-level or sum of unique lot estimates
            val_str = txt(n.find("./cac:ProcurementProject/cac:RequestedTenderTotal/cbc:EstimatedOverallContractAmount", NS))
            val = 0.0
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

            # Award criteria types & quality weight
            crit_types = set()
            quality_weight = 0.0
            price_weight = 0.0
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
                elif ct == "price":
                    price_weight += w
            if not crit_types:
                for ac in n.findall(".//cac:AwardingTerms/cac:AwardingCriterion", NS):
                    ct = txt(ac.find("cbc:AwardingCriterionTypeCode", NS)).lower()
                    if ct:
                        crit_types.add(ct)

            if not crit_types:
                continue

            is_value_based = ("quality" in crit_types) or ("cost" in crit_types)
            low_text = f"{title} {desc}".lower()
            has_collab_kw = any(k in low_text for k in ["allians", "kaheetapil", "koostööhange", "koostööleping"])
            is_collab = (proc in COLLAB_PROCS) or has_collab_kw

            # Keep latest notice per ContractFolderID
            prev = by_folder.get(folder_id)
            if prev and prev["issueDate"] > issue_date:
                continue

            by_folder[folder_id] = {
                "folderId": folder_id,
                "rhrRef": rhr_ref,
                "year": year,
                "month": m,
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
    return list(by_folder.values()), months_loaded


def parse_awards_competition(year: int, max_month: int):
    """Compute competition stats (tenders received) for CPV 45* awards."""
    tenders_45 = []
    tenders_71 = []
    for m in range(1, max_month + 1):
        raw = fetch_month_xml("notice_award", year, m)
        if not raw:
            continue
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            continue
        for n in root:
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


def update_public_dashboard_md(stats_2026, stats_2025, buyers_2026, comp_2026, period_label_2026: str):
    path = os.path.join(VAULT_DIR, "Veeb", "Pikk vaade 2035 — seiretöölaud.md")
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()

    c45 = stats_2026["c45"]
    c45_1m = stats_2026["c45_1m"]
    c45_5m = stats_2026["c45_5m"]
    c71 = stats_2026["c71"]
    c45_25 = stats_2025["c45"]
    c45_1m_25 = stats_2025["c45_1m"]
    c71_25 = stats_2025["c71"]

    today_str = datetime.date.today().strftime("%Y-%m-%d")

    section_md = f"""## Avalikud ehitus- ja projekteerimishanked (RHR seire)

Kolmanda suure sammu (avalik sektor targa tellijana) tegelikku seisu mõõdab otse Riigihangete registri (RHR) avaandmetest arvutatud väärtuspõhiste ja koostöiste hangete osakaal. Periood: **{period_label_2026}** *(avaliku sektori hankijad; korteriühistute ja erasektori toetushanked on välja jäetud)*.

| Kategooria ({period_label_2026}) | Hankeid | Väärtuspõhiseid (%) | Madalaim hind (%) | Võrdlus ja detail (2025 vs 2026) |
|---|---:|---:|---:|---|
| Ehitustööd kokku (CPV 45) | {c45['total']} | {fmt_et(c45['valueBasedPct'])}% | {fmt_et(c45['priceOnlyPct'])}% | Väärtuspõhiseid {c45['valueBased']} tk ({fmt_et(c45['vbValPct'])}% eeldatavast mahust; 2025: {fmt_et(c45_25['valueBasedPct'])}%) |
| Suured ehitushanked ≥ 1 M€ (CPV 45) | {c45_1m['total']} | {fmt_et(c45_1m['valueBasedPct'])}% | {fmt_et(c45_1m['priceOnlyPct'])}% | Väärtuspõhiseid {c45_1m['valueBased']} tk · koostöiseid menetlusi {c45_1m['collab']} tk (2025: {fmt_et(c45_1m_25['valueBasedPct'])}%) |
| Suurprojektid ≥ 5 M€ (CPV 45) | {c45_5m['total']} | {fmt_et(c45_5m['valueBasedPct'])}% | {fmt_et(c45_5m['priceOnlyPct'])}% | Väärtuspõhiseid {c45_5m['valueBased']} tk ({fmt_et(c45_5m['vbValMln'])} / {fmt_et(c45_5m['totalValMln'])} M€) · koostöiseid {c45_5m['collab']} tk |
| Projekteerimine ja arhitektuur (CPV 71) | {c71['total']} | {fmt_et(c71['valueBasedPct'])}% | {fmt_et(c71['priceOnlyPct'])}% | Väärtuspõhiseid {c71['valueBased']} tk (sh ideekonkursid; 2025: {fmt_et(c71_25['valueBasedPct'])}%) |

### Suurtellijate võrdlus ({period_label_2026}, CPV 45 + 71)

| Hankija | Hankeid | Väärtuspõhiseid | Osakaal | Koostöiseid menetlusi |
|---|---:|---:|---:|---:|
"""
    for bname, bs in buyers_2026:
        section_md += f"| {bname} | {bs['total']} | {bs['valueBased']} | {fmt_et(bs['valueBasedPct'])}% | {bs['collab']} |\n"

    section_md += f"""
### Metoodika ja allikad

- **Allikas:** Riigihangete registri (RHR) avalikud eForms XML avaandmed (`riigihanked.riik.ee`, uuendatud {today_str}). Iga hange on arvestatud üks kord (`ContractFolderID` põhjal).
- **Väärtuspõhine vs madalaim hind:** väärtuspõhiseks loetakse hanked, kus RHR hindamiskriteeriumides on lisaks hinnale (või selle asemel) kvaliteedi- või elukaarekulu kriteerium (`quality` / `cost`).
- **Koostöine menetlus:** konkurentsipõhine läbirääkimistega menetlus, võistlev dialoog, innovatsioonipartnerlus või allianss-/kaheetapiline hange. Lepingu sõlmimise teadete (`notice_award`) põhjal oli 2026. a ehitushangetel keskmiselt **{fmt_et(comp_2026['avg45'])}** (mediaan {fmt_et(comp_2026['med45'])}) pakkujat.
- **Mida avaandmed ei näita:** RHR XML ei kajasta kvaliteedikriteeriumide sisulist taset ega tellija tegelikku kaasatust eeltöös ja alternatiivide otsimisel (vt mudelivaliku põhimõtteid kaardil [[Väärtuspõhised hanked]]).
"""

    # Replace existing RHR section or insert before ## Tegevuste täitmise ülevaade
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

    # Update KPI #9 baseline/actual line cleanly
    kpi9_re = re.compile(r"^\| \*\*9\*\* \|[^\n]+$", flags=re.M)
    kpi9_new = (
        f"| **9** | **Madalaima hinna kriteeriumiga ehitus- ja projekteerimishangete osakaal** (% hangete arvust ja mahust) "
        f"| **Samm 3 (`3.4`)** "
        f"| Ehitus (CPV 45): {fmt_et(c45['priceOnlyPct'])}% (≥1 M€: {fmt_et(c45_1m['priceOnlyPct'])}%); projekteerimine: {fmt_et(c71['priceOnlyPct'])}% ({period_label_2026}) "
        f"| **≤ 50% (2030)** *(vrd Soome 54%)* | Riigihangete register (RHR XML avaandmed) | Kvartaalne |"
    )
    if kpi9_re.search(text):
        text = kpi9_re.sub(kpi9_new, text)

    # Update uuendatud date
    text = re.sub(r"^uuendatud:\s*.*$", f"uuendatud: {today_str}", text, count=1, flags=re.M)

    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"Updated public dashboard: {path}")


def write_internal_radar_md(items_2026, period_label_2026: str):
    path = os.path.join(VAULT_DIR, "Sisendid", "RHR suurhangete seire.md")
    today_str = datetime.date.today().strftime("%Y-%m-%d")

    # Select large procurements: CPV 45 >= 2 M€ OR CPV 71 >= 200 k€ (or any allianss/collab >= 500k)
    large_45 = [
        x for x in items_2026
        if x["cpvGroup"] == "45" and (x["val"] >= 2_000_000 or x["hasAllianss"] or (x["isCollab"] and x["val"] >= 500_000))
    ]
    large_71 = [
        x for x in items_2026
        if x["cpvGroup"] == "71" and x["val"] >= 200_000
    ]
    large_45.sort(key=lambda x: (x["issueDate"], x["val"]), reverse=True)
    large_71.sort(key=lambda x: (x["issueDate"], x["val"]), reverse=True)

    # Highlight potential model-mismatch flags (100% price + high value / renovation / design-build)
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
        f"> Periood: **{period_label_2026}** · Uuendatud: **{today_str}**. Sõelub RHR eForms XML avaandmetest välja avaliku sektori suuremad ehitushanked (`CPV 45 ≥ 2 M€`) ja projekteerimishanked (`CPV 71 ≥ 200 k€`), et *Hea tava* töörühm näeks aegsasti võimalikke mudeli-ebakõlasid ja häid koostöönäiteid.",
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

    collab_good = [x for x in items_2026 if x["cpvGroup"] == "45" and (x["isValueBased"] or x["isCollab"]) and (x["val"] >= 500_000 or x["hasAllianss"])]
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
    prev_year = cur_year - 1

    print(f"Fetching RHR notices for {prev_year} (01-12) and {cur_year} (01-{today.month:02d})...")
    items_prev, months_prev = parse_notices_year(prev_year, 12)
    items_cur, months_cur = parse_notices_year(cur_year, today.month)
    comp_cur = parse_awards_competition(cur_year, today.month)

    def pack_stats(items):
        c45 = [x for x in items if x["cpvGroup"] == "45"]
        c71 = [x for x in items if x["cpvGroup"] == "71"]
        return {
            "c45": summarize_group(c45),
            "c45_1m": summarize_group([x for x in c45 if x["val"] >= 1_000_000]),
            "c45_5m": summarize_group([x for x in c45 if x["val"] >= 5_000_000]),
            "c71": summarize_group(c71),
        }

    stats_prev = pack_stats(items_prev)
    stats_cur = pack_stats(items_cur)

    # Major buyers table (current year, CPV 45 + 71)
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

    last_m = max(months_cur) if months_cur else today.month
    period_label = f"01–{last_m:02d}.{cur_year}" if last_m < 12 else f"{cur_year}"

    print(f"=== {prev_year} (months {len(months_prev)}) ===")
    print(json.dumps(stats_prev, ensure_ascii=False, indent=2))
    print(f"=== {period_label} (months {len(months_cur)}) ===")
    print(json.dumps(stats_cur, ensure_ascii=False, indent=2))
    print("Competition 2026:", comp_cur)
    print("Major buyers:")
    for b, bs in buyers_rows:
        print(f"  {b:44s}: total={bs['total']:4d}, vb={bs['valueBased']:3d} ({bs['valueBasedPct']:4.1f}%), collab={bs['collab']:2d}")

    update_public_dashboard_md(stats_cur, stats_prev, buyers_rows, comp_cur, period_label)
    write_internal_radar_md(items_cur, period_label)


if __name__ == "__main__":
    main()
