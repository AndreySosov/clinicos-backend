from __future__ import annotations

import json
import re
import sys
from pathlib import Path

CATEGORIES: dict[str, str | None] = {
    "3.1": "medical_general",
    "3.2": "cosmetology",
    "3.3": "personal_data",
    "3.4": "sanitary",
    "3.5": "medical_documents",
    "3.6": "medical_equipment_and_drugs",
    "3.7": "employment",
    "3.8": "advertising_and_consumer_protection",
    "3.9": "fire_safety",
    "3.10": "business_general",
    "3.11": None,
    "3.12": "regional",
}
ACT = re.compile(
    r"^- (Федеральный закон|Приказ|Постановление|СП |СанПиН|ТР ТС|Трудовой кодекс|"
    r"Гражданский кодекс|Налоговый кодекс|Кодекс РФ|Закон РФ|ГК РФ|323-ФЗ)"
)
DATE = re.compile(r"от (\d{1,2})\.(\d{1,2})\.(\d{4})")
NUMBER = re.compile(r"№\s*([0-9]+(?:-[А-ЯЁа-яёA-Za-z0-9]+)?(?:/[0-9]+н?)?)")


def main() -> None:
    source = Path(sys.argv[1])
    output = Path("src/regulations/legal_act_catalog.json")
    rows: dict[str, dict] = {}
    category: str | None = "business_general"
    historical = False
    for line in source.read_text(encoding="utf-8-sig").splitlines():
        heading = re.match(r"### (3\.\d+)\.", line)
        if heading:
            section = heading.group(1)
            category = CATEGORIES.get(section, "business_general")
            historical = section == "3.11"
            continue
        if not ACT.match(line):
            continue
        label = line[2:].split(" — ", 1)[0].strip().rstrip(".")
        raw_label = label
        date_match = DATE.search(label)
        adopted = None
        if date_match:
            adopted = (
                f"{date_match.group(3)}-{int(date_match.group(2)):02}-{int(date_match.group(1)):02}"
            )
        number_match = NUMBER.search(label)
        number = number_match.group(1) if number_match else None
        article_match = re.search(r"статья\s+([0-9.]+)", label, re.IGNORECASE)
        act_type = next(
            (
                name.strip()
                for name in (
                    "Федеральный закон",
                    "Приказ",
                    "Постановление",
                    "СП",
                    "СанПиН",
                    "ТР ТС",
                    "Трудовой кодекс",
                    "Гражданский кодекс",
                    "Налоговый кодекс",
                    "Кодекс РФ",
                    "Закон РФ",
                    "ГК РФ",
                    "323-ФЗ",
                )
                if label.startswith(name)
            ),
            "other",
        )
        if label.startswith("ГК РФ"):
            act_type = "Кодекс"
            number = "ГК РФ"
            label = "Гражданский кодекс РФ"
        elif label.startswith("Гражданский кодекс"):
            act_type = "Кодекс"
            number = "ГК РФ"
        elif label.startswith("323-ФЗ"):
            act_type = "Федеральный закон"
            number = "323-ФЗ"
        if not number and act_type in {
            "Трудовой кодекс",
            "Налоговый кодекс",
            "Кодекс РФ",
        }:
            number = label.split(" ", 2)[-1]
        key_base = f"{act_type}|{number or label}"
        existing_key = next(
            (
                k
                for k, v in rows.items()
                if v["dedup_key"] == key_base
                and (not adopted or not v.get("adopted_on") or v.get("adopted_on") == adopted)
            ),
            None,
        )
        key = existing_key or (
            "ru-civil-code"
            if number == "ГК РФ"
            else re.sub(
                r"[^a-z0-9]+", "-", f"{act_type}-{adopted or 'undated'}-{number or label}".lower()
            ).strip("-")
        )
        if key not in rows:
            rows[key] = {
                "id": key,
                "dedup_key": key_base,
                "official_title": label[:1000],
                "act_type": act_type,
                "number": number,
                "adopted_on": adopted,
                "issuing_authority": None,
                "jurisdiction": "supranational"
                if act_type == "ТР ТС"
                else ("regional" if historical else "federal"),
                "categories": [],
                "article_refs": [],
                "legacy_alias_ids": [],
                "source_url": None,
                "source_publication_id": "",
                "legal_status": "unknown",
                "status_hint": "historical_list" if historical else "unverified",
                "verification_status": "unverified",
                "version_kind": "initial_publication",
                "monitor": False,
            }
        row = rows[key]
        if article_match and article_match.group(1) not in row["article_refs"]:
            row["article_refs"].append(article_match.group(1))
        old_ids = {
            "ГК РФ, статья 152.1": "undated-152-1",
            "323-ФЗ, статья 13": "undated-323-13",
            "323-ФЗ, статья 38": "undated-323-38",
        }
        if raw_label in old_ids and old_ids[raw_label] not in row["legacy_alias_ids"]:
            row["legacy_alias_ids"].append(old_ids[raw_label])
        if category is None and historical:
            if number in {"206н", "83н", "205н"}:
                category = "employment"
            elif number in {"947н", "834н"}:
                category = "medical_documents"
            elif label.startswith("СП 2.1.3678"):
                category = "sanitary"
        if category is not None and category not in row["categories"]:
            row["categories"].append(category)
    for row in rows.values():
        row.pop("dedup_key")
        row["categories"].sort()
        row["article_refs"].sort()
    curated = {
        "2006-07-27-152": {
            "official_title": "Федеральный закон от 27.07.2006 № 152-ФЗ «О персональных данных»",
            "issuing_authority": "Российская Федерация",
            "jurisdiction": "federal",
            "source_url": "http://pravo.gov.ru/proxy/ips/?docbody=&nd=102108261",
            "legal_status": "in_force",
            "verification_status": "official_source_currentness_unconfirmed",
            "version_kind": "consolidated_text",
            "monitor": True,
        },
        "2006-07-27-149": {
            "official_title": (
                "Федеральный закон от 27.07.2006 № 149-ФЗ «Об информации, информационных "
                "технологиях и о защите информации»"
            ),
            "issuing_authority": "Российская Федерация",
            "jurisdiction": "federal",
            "source_url": (
                "http://pravo.gov.ru/proxy/ips/?docbody=&link_id=0&nd=102108264"
                "&intelsearch=&firstDoc=1"
            ),
            "legal_status": "in_force",
            "verification_status": "official_consolidated_text",
            "version_kind": "consolidated_text",
        },
        "2011-05-04-99": {
            "official_title": (
                "Федеральный закон от 04.05.2011 № 99-ФЗ «О лицензировании отдельных "
                "видов деятельности»"
            ),
            "issuing_authority": "Российская Федерация",
            "jurisdiction": "federal",
            "source_url": "http://pravo.gov.ru/proxy/ips/?docbody=&nd=102147413",
            "legal_status": "in_force",
            "verification_status": "official_consolidated_text",
            "version_kind": "consolidated_text",
        },
        "2011-04-06-63": {
            "official_title": "Федеральный закон от 06.04.2011 № 63-ФЗ «Об электронной подписи»",
            "issuing_authority": "Российская Федерация",
            "jurisdiction": "federal",
            "source_url": "http://pravo.gov.ru/proxy/ips/?docbody=&nd=102146610",
            "legal_status": "in_force",
            "verification_status": "official_source_currentness_unconfirmed",
            "version_kind": "consolidated_text",
        },
        "2011-11-21-323": {
            "official_title": (
                "Федеральный закон от 21.11.2011 № 323-ФЗ "
                "«Об основах охраны здоровья граждан в Российской Федерации»"
            ),
            "issuing_authority": "Российская Федерация",
            "jurisdiction": "federal",
            "source_url": "http://pravo.gov.ru/proxy/ips/?docbody=&nd=102152259",
            "legal_status": "in_force",
            "verification_status": "official_source_currentness_unconfirmed",
            "version_kind": "consolidated_text",
            "monitor": True,
        },
        "2021-06-01-852": {
            "official_title": (
                "Постановление Правительства РФ от 01.06.2021 № 852 «О лицензировании "
                "медицинской деятельности (за исключением указанной деятельности, осуществляемой "
                "медицинскими организациями и другими организациями, входящими в частную систему "
                "здравоохранения, на территории инновационного центра «Сколково») и признании "
                "утратившими силу некоторых актов Правительства Российской Федерации»"
            ),
            "issuing_authority": "Правительство Российской Федерации",
            "jurisdiction": "federal",
            "source_url": "http://publication.pravo.gov.ru/document/0001202106020050",
            "source_publication_id": "0001202106020050",
            "legal_status": "in_force",
            "verification_status": "official_initial_publication",
            "version_kind": "initial_publication",
        },
        "2023-05-11-736": {
            "official_title": "Постановление Правительства РФ от 11.05.2023 № 736",
            "issuing_authority": "Правительство Российской Федерации",
            "jurisdiction": "federal",
            "source_url": "http://publication.pravo.gov.ru/document/0001202305120025",
            "source_publication_id": "0001202305120025",
            "legal_status": "partially_in_force",
            "verification_status": "official_initial_publication",
            "version_kind": "initial_publication",
        },
        "2026-05-30-659": {
            "official_title": (
                "Постановление Правительства РФ от 30.05.2026 № 659 «Об утверждении Правил "
                "предоставления медицинскими организациями платных медицинских услуг»"
            ),
            "issuing_authority": "Правительство Российской Федерации",
            "jurisdiction": "federal",
            "source_url": "http://publication.pravo.gov.ru/document/0001202606010083",
            "source_publication_id": "0001202606010083",
            "legal_status": "in_force",
            "verification_status": "official_initial_publication",
            "version_kind": "initial_publication",
            "monitor": True,
            "effective_on": "2026-09-01",
            "relations": [
                {
                    "target_id": "2023-05-11-736",
                    "relation_type": "partially_repeals",
                    "source_url": "http://publication.pravo.gov.ru/document/0001202606010083",
                },
                {
                    "target_id": "2023-05-11-736",
                    "relation_type": "amends",
                    "source_url": "http://publication.pravo.gov.ru/document/0001202606010083",
                },
            ],
        },
        "2025-06-24-156": {
            "official_title": (
                "Федеральный закон от 24.06.2025 № 156-ФЗ «О создании многофункционального "
                "сервиса обмена информацией и о внесении изменений в отдельные "
                "законодательные акты Российской Федерации»"
            ),
            "issuing_authority": "Российская Федерация",
            "jurisdiction": "federal",
            "source_url": "http://publication.pravo.gov.ru/document/0001202506240021",
            "source_publication_id": "0001202506240021",
            "legal_status": "in_force",
            "verification_status": "official_initial_publication",
            "version_kind": "initial_publication",
        },
    }
    for item in rows.values():
        if item["id"] in curated:
            item.update(curated[item["id"]])
    output.write_text(
        json.dumps(
            {"catalog_version": 1, "acts": list(rows.values())}, ensure_ascii=False, indent=2
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"catalog_acts={len(rows)} output={output}")


if __name__ == "__main__":
    main()
