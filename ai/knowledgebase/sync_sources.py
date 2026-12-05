"""Load official NVD 2015–2025 JSON feeds and MITRE CWE 5.0 into PostgreSQL.

The archives are verified, streamed from a temporary directory, and never
committed. Each source is replaced in one transaction, so a failed load leaves
the preceding version intact. This does not create embeddings or a new RAG.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tempfile
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import ijson
import psycopg
import simplejson
from defusedxml import ElementTree as SafeET


YEARS = tuple(range(2015, 2026))
NVD_BASE = "https://nvd.nist.gov/feeds/json/cve/2.0"
CWE_VERSION = "5.0"
CWE_URL = f"https://cwe.mitre.org/data/xml/cwec_v{CWE_VERSION}.xml.zip"
USER_AGENT = "PWN-AI-knowledgebase-loader/1.0 (NVD and MITRE CWE public feeds)"


def request(url: str) -> urllib.request.addinfourl:
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            return urllib.request.urlopen(
                urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=90
            )
        except Exception as exc:
            last_error = exc
            if attempt < 3:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"Could not fetch {url}: {last_error}")


def download(url: str, destination: Path) -> None:
    partial = destination.with_suffix(destination.suffix + ".part")
    with request(url) as response, partial.open("wb") as out:
        while block := response.read(1024 * 1024):
            out.write(block)
    partial.replace(destination)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def verified_member(path: Path, suffix: str, expected: dict[str, str] | None = None) -> tuple[str, str, str]:
    archive_hash = sha256_file(path)
    with zipfile.ZipFile(path) as archive:
        members = [name for name in archive.namelist() if name.endswith(suffix)]
        if len(members) != 1:
            raise ValueError(f"Expected one {suffix} in {path.name}; found {members}")
        name = members[0]
        info = archive.getinfo(name)
        if info.file_size > 1024 * 1024 * 1024:
            raise ValueError(f"Uncompressed source exceeds 1 GiB: {path.name}")
        digest = hashlib.sha256()
        size = 0
        with archive.open(name) as stream:
            while block := stream.read(1024 * 1024):
                digest.update(block)
                size += len(block)
    content_hash = digest.hexdigest()
    if expected:
        if content_hash.lower() != expected["sha256"].lower() or size != int(expected["size"]):
            raise ValueError(f"NVD META hash/size mismatch: {path.name}")
    return name, archive_hash, content_hash


def parse_meta(text: str) -> dict[str, str]:
    result = dict(line.strip().split(":", 1) for line in text.splitlines() if ":" in line)
    if not re.fullmatch(r"[0-9a-fA-F]{64}", result.get("sha256", "")):
        raise ValueError("NVD META has no valid SHA-256")
    if not result.get("size", "").isdigit():
        raise ValueError("NVD META has no valid size")
    return result


def utc_date(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def text_of(element: Any | None) -> str:
    return " ".join(" ".join(element.itertext()).split()) if element is not None else ""


def child(element: Any, name: str) -> Any | None:
    return element.find(f"{{*}}{name}")


def source_hash(conn: psycopg.Connection, source_key: str) -> str | None:
    row = conn.execute(
        "SELECT content_sha256 FROM kb.source_imports WHERE source_key = %s", (source_key,)
    ).fetchone()
    return row[0].strip() if row else None


def record_source(
    conn: psycopg.Connection, key: str, kind: str, version: str, url: str,
    archive_hash: str, content_hash: str, modified: datetime | None,
    count: int, details: dict[str, Any],
) -> None:
    conn.execute(
        """INSERT INTO kb.source_imports
           (source_key, source_kind, source_version, source_url, archive_sha256,
            content_sha256, source_modified, record_count, details)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
           ON CONFLICT (source_key) DO UPDATE SET
             source_kind = EXCLUDED.source_kind, source_version = EXCLUDED.source_version,
             source_url = EXCLUDED.source_url, archive_sha256 = EXCLUDED.archive_sha256,
             content_sha256 = EXCLUDED.content_sha256, source_modified = EXCLUDED.source_modified,
             record_count = EXCLUDED.record_count, details = EXCLUDED.details,
             imported_at = now()""",
        (key, kind, version, url, archive_hash, content_hash, modified, count, json.dumps(details)),
    )


def load_cwe(conn: psycopg.Connection, archive_path: Path) -> None:
    member, archive_hash, content_hash = verified_member(archive_path, ".xml")
    if source_hash(conn, "mitre-cwe-5.0") == content_hash:
        print("CWE 5.0: unchanged")
        return
    with zipfile.ZipFile(archive_path) as archive:
        root = SafeET.fromstring(archive.read(member))
    if root.attrib.get("Version") != CWE_VERSION:
        raise ValueError(f"Unexpected CWE version: {root.attrib.get('Version')}")

    entries: list[tuple[Any, ...]] = []
    relations: list[tuple[Any, ...]] = []
    documents: list[tuple[Any, ...]] = []
    references: list[tuple[Any, ...]] = []
    counts: dict[str, int] = {}
    for container_name, kind in (("Weaknesses", "weakness"), ("Groupings", "grouping"), ("Views", "view")):
        container = child(root, container_name)
        if container is None:
            raise ValueError(f"CWE XML lacks {container_name}")
        counts[kind] = len(container)
        for node in container:
            cwe_id = int(node.attrib["ID"])
            name = node.attrib["Name"]
            summary_node = next((found for name_part in ("Description", "Summary", "Objective")
                                 if (found := child(node, name_part)) is not None), None)
            summary = text_of(summary_node)
            extended = text_of(child(node, "Extended_Description"))
            entries.append((cwe_id, kind, name, node.attrib.get("Status"),
                            node.attrib.get("Abstraction"), summary, extended,
                            SafeET.tostring(node, encoding="unicode")))
            for relationship_container in ("Related_Weaknesses", "Members"):
                group = child(node, relationship_container)
                if group is None:
                    continue
                for link in group:
                    target = link.attrib.get("CWE_ID")
                    if target and target.isdigit():
                        relations.append((cwe_id, int(target),
                                          link.attrib.get("Nature") or link.tag.split("}")[-1],
                                          int(link.attrib.get("View_ID", "0")), link.attrib.get("Ordinal")))
            document_id = f"CWE-{cwe_id}"
            aliases_node = child(node, "Alternate_Terms")
            aliases = [term for item in (aliases_node or [])
                       if (term := text_of(child(item, "Term")))]
            body = "\n".join(part for part in (
                f"{document_id}: {name}",
                "Alternate terms: " + ", ".join(aliases) if aliases else "",
                summary, extended,
            ) if part)
            body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
            documents.append((document_id, "mitre_cwe", document_id, None, name, body,
                              f"https://cwe.mitre.org/data/definitions/{cwe_id}.html",
                              body_hash, json.dumps({"kind": kind, "status": node.attrib.get("Status"),
                                                     "version": CWE_VERSION})))
    global_refs = child(root, "External_References")
    if global_refs is not None:
        for ref in global_refs:
            references.append((ref.attrib["Reference_ID"], text_of(child(ref, "Title")),
                               text_of(child(ref, "URL")), SafeET.tostring(ref, encoding="unicode")))
    if not entries or len({row[0] for row in entries}) != len(entries):
        raise ValueError("CWE entries missing or have duplicate IDs")

    with conn.transaction():
        conn.execute("DELETE FROM kb.documents WHERE source_kind = 'mitre_cwe'")
        conn.execute("DELETE FROM kb.cwe_relationships")
        conn.execute("DELETE FROM kb.cwe_entries")
        conn.execute("DELETE FROM kb.cwe_external_references")
        with conn.cursor() as cur:
            with cur.copy("COPY kb.cwe_entries (cwe_id, kind, name, status, abstraction, summary, extended_description, raw_xml) FROM STDIN") as copy:
                for row in entries:
                    copy.write_row(row)
            with cur.copy("COPY kb.cwe_relationships (source_id, target_id, nature, view_id, ordinal) FROM STDIN") as copy:
                for row in {item[:4]: item for item in relations}.values():
                    copy.write_row(row)
            with cur.copy("COPY kb.cwe_external_references (reference_id, title, url, raw_xml) FROM STDIN") as copy:
                for row in references:
                    copy.write_row(row)
            with cur.copy("COPY kb.documents (document_id, source_kind, source_id, source_year, title, body, source_url, content_sha256, metadata) FROM STDIN") as copy:
                for row in documents:
                    copy.write_row(row)
        record_source(conn, "mitre-cwe-5.0", "mitre_cwe", CWE_VERSION, CWE_URL,
                      archive_hash, content_hash, None, len(entries),
                      {**counts, "relationships": len({item[:4] for item in relations}),
                       "external_references": len(references)})
    print(f"CWE {CWE_VERSION}: {len(entries)} entries ({counts})")


def load_nvd(conn: psycopg.Connection, year: int, archive_path: Path, meta: dict[str, str]) -> None:
    name, archive_hash, content_hash = verified_member(archive_path, ".json", meta)
    source_key = f"nvd-{year}"
    if source_hash(conn, source_key) == content_hash:
        print(f"NVD {year}: unchanged")
        return
    with zipfile.ZipFile(archive_path) as archive:
        expected_count = next(ijson.items(archive.open(name), "totalResults"))
    weakness_rows: list[tuple[str, str, str, str]] = []
    reference_rows: list[tuple[str, str, str, str]] = []
    document_rows: list[tuple[Any, ...]] = []
    count = 0

    with conn.transaction():
        conn.execute("DELETE FROM kb.documents WHERE source_kind = 'nvd_cve' AND source_year = %s", (year,))
        conn.execute("DELETE FROM kb.cves WHERE cve_year = %s", (year,))
        with zipfile.ZipFile(archive_path) as archive, conn.cursor() as cur:
            with cur.copy("COPY kb.cves (cve_id, cve_year, source_identifier, published, last_modified, vuln_status, description_en, raw) FROM STDIN") as copy:
                for wrapper in ijson.items(archive.open(name), "vulnerabilities.item"):
                    cve = wrapper["cve"]
                    cve_id = cve["id"]
                    if not cve_id.startswith(f"CVE-{year}-"):
                        raise ValueError(f"Feed year mismatch: {cve_id} in {year}")
                    description = next((entry["value"] for entry in cve.get("descriptions", [])
                                        if entry.get("lang") == "en"), "")
                    copy.write_row((cve_id, year, cve.get("sourceIdentifier"),
                                    utc_date(cve.get("published")), utc_date(cve.get("lastModified")),
                                    cve.get("vulnStatus"), description,
                                    simplejson.dumps(cve, use_decimal=True, separators=(",", ":"))))
                    weakness_codes: set[str] = set()
                    for weakness in cve.get("weaknesses", []):
                        for item in weakness.get("description", []):
                            code = item.get("value", "")
                            if code:
                                weakness_rows.append((cve_id, code, weakness.get("source", ""),
                                                      weakness.get("type", "")))
                                weakness_codes.add(code)
                    for ref in cve.get("references", []):
                        if ref.get("url"):
                            reference_rows.append((cve_id, ref["url"], ref.get("source", ""),
                                                   json.dumps(ref.get("tags", []))))
                    body = f"{cve_id}\n{description}\nWeaknesses: {', '.join(sorted(weakness_codes))}".strip()
                    document_rows.append((cve_id, "nvd_cve", cve_id, year, cve_id, body,
                                          f"https://nvd.nist.gov/vuln/detail/{cve_id}",
                                          hashlib.sha256(body.encode("utf-8")).hexdigest(),
                                          json.dumps({"year": year, "status": cve.get("vulnStatus"),
                                                      "weaknesses": sorted(weakness_codes)})))
                    count += 1
        if count != expected_count:
            raise ValueError(f"NVD {year} expected {expected_count} CVEs, loaded {count}")
        with conn.cursor() as cur:
            with cur.copy("COPY kb.cve_cwes (cve_id, weakness_code, source, assessment_type) FROM STDIN") as copy:
                for row in dict.fromkeys(weakness_rows):
                    copy.write_row(row)
            with cur.copy("COPY kb.cve_references (cve_id, url, source, tags) FROM STDIN") as copy:
                for row in {item[:3]: item for item in reference_rows}.values():
                    copy.write_row(row)
            with cur.copy("COPY kb.documents (document_id, source_kind, source_id, source_year, title, body, source_url, content_sha256, metadata) FROM STDIN") as copy:
                for row in document_rows:
                    copy.write_row(row)
        record_source(conn, source_key, "nvd_cve", "2.0",
                      f"{NVD_BASE}/nvdcve-2.0-{year}.json.zip", archive_hash,
                      content_hash, utc_date(meta.get("lastModifiedDate")), count,
                      {"feed_year": year, "weakness_links": len(set(weakness_rows)),
                       "references": len({item[:3] for item in reference_rows})})
    print(f"NVD {year}: {count} CVEs, {len(set(weakness_rows))} weakness links")


def write_manifest(conn: psycopg.Connection, path: Path) -> None:
    rows = conn.execute(
        """SELECT source_key, source_kind, source_version, source_url,
                  trim(archive_sha256), trim(content_sha256), source_modified,
                  record_count, imported_at, details
           FROM kb.source_imports
           WHERE source_kind IN ('nvd_cve', 'mitre_cwe')
           ORDER BY source_key"""
    ).fetchall()
    sources = [dict(zip(("key", "kind", "version", "url", "archive_sha256", "content_sha256",
                         "source_modified", "record_count", "imported_at", "details"), row))
               for row in rows]
    counts = conn.execute(
        """SELECT (SELECT count(*) FROM kb.cves), (SELECT count(*) FROM kb.cwe_entries),
                  (SELECT count(*) FROM kb.documents
                   WHERE source_kind IN ('nvd_cve', 'mitre_cwe')),
                  (SELECT extversion FROM pg_extension WHERE extname = 'vector')"""
    ).fetchone()
    result = {"scope": {"nvd_cve_years": list(YEARS), "mitre_cwe_version": CWE_VERSION},
              "counts": dict(zip(("cves", "cwe_entries", "public_documents", "pgvector_version"), counts)),
              "sources": sources}
    path.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default="dbname=pwnai_knowledgebase",
                        help="PostgreSQL connection string; defaults to local peer-auth database")
    parser.add_argument("--years", nargs="+", type=int, default=YEARS,
                        help="Subset of CVE-ID years to load (2015–2025)")
    parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("source-manifest.json"))
    args = parser.parse_args()
    if any(year not in YEARS for year in args.years) or len(set(args.years)) != len(args.years):
        parser.error("--years must be unique CVE-ID years from 2015 through 2025")
    with tempfile.TemporaryDirectory(prefix="pwnai-kb-") as staging, psycopg.connect(args.dsn, autocommit=True) as conn:
        staging_dir = Path(staging)
        cwe_zip = staging_dir / f"cwec_v{CWE_VERSION}.xml.zip"
        download(CWE_URL, cwe_zip)
        load_cwe(conn, cwe_zip)
        for year in args.years:
            stem = f"nvdcve-2.0-{year}"
            meta_url = f"{NVD_BASE}/{stem}.meta"
            with request(meta_url) as response:
                meta = parse_meta(response.read().decode("ascii"))
            if source_hash(conn, f"nvd-{year}") == meta["sha256"].lower():
                print(f"NVD {year}: unchanged")
                continue
            archive_path = staging_dir / f"{stem}.json.zip"
            download(f"{NVD_BASE}/{stem}.json.zip", archive_path)
            load_nvd(conn, year, archive_path, meta)
            archive_path.unlink()
        write_manifest(conn, args.manifest)


if __name__ == "__main__":
    main()
