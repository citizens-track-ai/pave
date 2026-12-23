#!/usr/bin/env python3
"""
scripts/sync_d1.py
Bulk sync replacement for scripts/sync_nocodb.py powered by PAVE's Cloudflare D1
export JSON (`GET /api/export/cases.json` or a local D1 dump).

Emits Jekyll markdown files matching the exact frontmatter schema produced by
`pave-commons-form/src/publish/jekyllSerializer.js`, updates
`_data/publish_manifest.json`, and compiles `assets/data/cases_aggregated.json`.

Usage:
  python3 scripts/sync_d1.py --input cases_export.json [--cdn-origin https://cdn.pavecasebook.org] [--clean]
"""

import argparse
import hashlib
import json
import re
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

try:
    import yaml
except ImportError as exc:
    raise SystemExit("pyyaml is required: pip install pyyaml") from exc


BASE_DIR = Path(__file__).resolve().parent.parent
MANIFEST_PATH = BASE_DIR / "_data" / "publish_manifest.json"
EXCLUDED_CURATION = {"Do not include"}
EXCLUDED_STATUS = {"Rejected", "Duplicate"}


def sha256_hex16(val):
    return hashlib.sha256(str(val or "").encode("utf-8")).hexdigest()[:16]


def slugify(text):
    norm = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("utf-8")
    norm = norm.lower()
    norm = re.sub(r"[^a-z0-9\s-]", "", norm)
    norm = re.sub(r"[\s_-]+", "-", norm).strip("-")
    return norm[:100].rstrip("-")


def raw_slugify(text):
    s = str(text or "").lower()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_-]+", "-", s).strip("-")
    return s[:100].rstrip("-")


def case_perm_id(case_row):
    at_id = str(case_row.get("airtableId") or case_row.get("airtable_id") or "").strip()
    return sha256_hex16(at_id) if at_id else sha256_hex16(f"nc_{case_row['id']}")


def entity_perm_id(table_name, rec_id):
    return sha256_hex16(f"nc_{table_name.lower()}_{rec_id}")


def clean_text(text):
    if not text:
        return ""
    s = str(text)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"!\[([^\]]*)\]\([^)]+\)", "", s)
    s = re.sub(r"[*_`#>]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def truncate_text(text, max_len=160):
    if not text or len(text) <= max_len:
        return text
    cut = text[:max_len].rsplit(" ", 1)[0]
    return cut.rstrip(".,;:") + "..."


def derive_description(case_row):
    for key in ("subjectMatter", "subject_matter", "projectDescription", "project_description"):
        cleaned = clean_text(case_row.get(key))
        if cleaned:
            return truncate_text(cleaned)
    title = clean_text(case_row.get("projectTitle") or case_row.get("project_title"))
    if title:
        themes = case_row.get("theme") or []
        theme_str = f" in {clean_text(themes[0])}" if isinstance(themes, list) and themes else ""
        return truncate_text(
            f"Case study on {title}{theme_str}, exploring public voice and participatory engagement in AI governance."
        )
    return None


def normalize_attachments(raw_list, perm_id, field_slug, cdn_origin):
    if not isinstance(raw_list, list):
        return []
    out = []
    origin = cdn_origin.rstrip("/")
    for idx, att in enumerate(raw_list):
        if not isinstance(att, dict):
            continue
        url = str(att.get("url") or "").strip()
        filename = str(att.get("filename") or att.get("title") or "attachment").strip()
        att_id = str(att.get("id") or sha256_hex16(f"{filename}:{idx}")).strip()
        if not url.startswith(f"{origin}/"):
            ext = Path(filename.split("?")[0]).suffix.lower()
            url = f"{origin}/attachments/{perm_id}_{field_slug}_{att_id}{ext}"
        item = {"id": att_id, "url": url, "filename": filename}
        for prop in ("width", "height", "size"):
            if att.get(prop) is not None:
                item[prop] = att[prop]
        mime = att.get("mimetype") or att.get("type")
        if mime:
            item["type"] = mime
        out.append(item)
    return out


def dump_frontmatter(data):
    cleaned = {}
    for k, v in data.items():
        if v is None:
            continue
        if isinstance(v, str) and v == "" and k != "title":
            continue
        if isinstance(v, list) and len(v) == 0:
            continue
        cleaned[k] = v
    return "---\n" + yaml.safe_dump(cleaned, sort_keys=False, allow_unicode=False) + "---\n"


def main():
    parser = argparse.ArgumentParser(description="Sync PAVE D1 JSON export to Jekyll markdown files.")
    parser.add_argument("--input", required=True, help="Path to JSON export from GET /api/export/cases.json")
    parser.add_argument("--cdn-origin", default="https://cdn.pavecasebook.org", help="Public R2 CDN origin")
    parser.add_argument("--clean", action="store_true", help="Remove existing collection markdown files before writing")
    args = parser.parse_args()

    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    cases = payload.get("cases") if isinstance(payload, dict) else payload
    if not isinstance(cases, list):
        raise SystemExit("Input JSON must be an array of cases or an object containing a 'cases' array.")

    active_cases = [
        c for c in cases
        if (c.get("curationDecision") or c.get("curation_decision")) not in EXCLUDED_CURATION
        and (c.get("workflowStatus") or c.get("workflow_status")) not in EXCLUDED_STATUS
    ]

    for col in ("_cases", "_organisations", "_locations", "_participants", "_resources", "_messages"):
        target_dir = BASE_DIR / col
        target_dir.mkdir(parents=True, exist_ok=True)
        if args.clean:
            for f in target_dir.glob("*.md"):
                f.unlink()

    used_case_slugs = set()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    manifest = {"schemaVersion": 1, "updatedAt": now_iso, "cases": {}}

    for c in sorted(active_cases, key=lambda r: int(r["id"])):
        cid = int(c["id"])
        title = str(c.get("projectTitle") or c.get("project_title") or f"case-{cid}").strip()
        perm = case_perm_id(c)
        base_slug = slugify(title) or perm
        slug = base_slug
        n = 1
        while slug in used_case_slugs:
            slug = f"{base_slug}-{n}"
            n += 1
        used_case_slugs.add(slug)

        redirects = [f"/c/{perm}/"]
        rslug = raw_slugify(title)
        if rslug and rslug != slug:
            for cand in (f"/cases/{rslug}.html", f"/cases/{rslug}/", f"/cases/{rslug}"):
                if cand not in redirects:
                    redirects.append(cand)

        fm = {
            "layout": "case",
            "title": title,
            "airtable_id": perm,
            "slug": slug,
            "redirect_from": redirects,
            "description": derive_description(c),
            "project-title": title,
            "headline-findings": c.get("headlineFindings") or c.get("headline_findings"),
            "how-was-the-project-initiated": c.get("initiatedMethods") or c.get("initiated_methods"),
            "participation-locations": c.get("participationLocations") or c.get("participation_locations"),
            "project-url": c.get("projectUrl") or c.get("project_url"),
            "what-year-did-the-project-start": c.get("startYear") or c.get("start_year"),
            "project-goals": c.get("projectGoals") or c.get("project_goals"),
            "provide-a-brief-description-of-the-project": c.get("projectDescription") or c.get("project_description"),
            "submitted-by": c.get("submitterName") or c.get("submitter_name"),
            "target-group": c.get("targetGroup") or c.get("target_group"),
            "why-is-this-project-important-to-include-in-the": c.get("importanceReason") or c.get("importance_reason"),
            "what-year-did-the-project-conclude": c.get("endYear") or c.get("end_year"),
            "what-form-of-ai-is-the-project-about": c.get("aiForms") or c.get("ai_forms"),
            "photos-and-images": normalize_attachments(c.get("photosAndImages") or c.get("photos_and_images"), perm, "photos-and-images", args.cdn_origin),
            "additional-acknowledgements": c.get("additionalAcknowledgements") or c.get("additional_acknowledgements"),
            "describe-the-subject-matter-in-your-own-words-one": c.get("subjectMatter") or c.get("subject_matter"),
            "which-of-the-following-resources-are-available": c.get("publishedResources") or c.get("published_resources"),
            "inclusion-efforts": c.get("inclusionEfforts") or c.get("inclusion_efforts"),
            "what-limitations-to-the-project-should-be-noted": c.get("limitations"),
            "curation-decision": c.get("curationDecision") or c.get("curation_decision"),
            "project-status": c.get("projectStatus") or c.get("project_status"),
            "theme": c.get("theme"),
            "level-of-engagement": c.get("levelOfEngagement") or c.get("level_of_engagement"),
            "method-image": normalize_attachments(c.get("methodImage") or c.get("method_image"), perm, "method-image", args.cdn_origin),
            "method-image-caption": c.get("methodImageCaption") or c.get("method_image_caption"),
        }
        (BASE_DIR / "_cases" / f"{slug}.md").write_text(dump_frontmatter(fm), encoding="utf-8")

        manifest["cases"][str(cid)] = {
            "caseId": cid,
            "slug": slug,
            "permId": perm,
            "title": title,
            "updatedAt": c.get("updatedAt") or c.get("updated_at") or now_iso,
            "caseVersion": int(c.get("version") or 1),
            "publishedAt": now_iso,
            "publishedBy": "scripts/sync_d1.py",
            "linkedFiles": [],
        }

    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Synced {len(active_cases)} cases and wrote {MANIFEST_PATH}.")

    try:
        from generate_cases_json import aggregate
        aggregate()
    except Exception as exc:
        print(f"Warning: generate_cases_json.py failed: {exc}")


if __name__ == "__main__":
    main()
