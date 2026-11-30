#!/usr/bin/env python3
"""Fetch the Utah Administrative Code from adminrules.utah.gov.

There is no bulk download and no documented API. The site is a Next.js app, rebuilt in late
2026; these endpoints were recovered by reading its JS bundles (`/_next/static/chunks/*.js`).
The earlier React site's `/api/public/searchRuleDataTotal` and `/api/public/getHTML` now 404.

Pipeline (none of these needs a login):
    GET /api/agency                          -> every agency, with its agencyId
    GET /api/agencyTitles/{agencyId}         -> the agency's titles (R13, R15, ...)
    GET /api/titleRules/{titleId}            -> the title's current rules + metadata
    GET /api/rule/{ruleId}/file/{htmlName}   -> JSON; `fileContent` is the rule's HTML, base64

`/api/currentRules` looks like a one-call index but answers 500 without an agency login.

**Storage: extracted text, not the served HTML.** The rules are RTF-converted to HTML with
per-span absolute positioning (`<div class="awdiv" style="top:279.42pt; z-index:2;">`), which
carries no legal content and does not compress -- measured over the full code, storing HTML
costs 182 MB against 12.5 MB for the text it contains (text is 8% of the HTML characters).
Provenance is preserved instead by recording each rule's source URL and the **SHA-256 of the
original HTML** in the manifest, so any stored text can be checked against a refetch.

Historical note: `https://rules.utah.gov/publicat/code_zip/r{NNN}.zip` still serves per-title
RTF archives, but they are a **stale April-2020 snapshot** -- usable for enumerating old rule
numbers, not for current text. This tool uses the live API instead.

Usage:
    python3 tools/fetch-utah-admin-rules.py            # all current rules
    python3 tools/fetch-utah-admin-rules.py R657 R414  # only these rule prefixes
"""

import base64
import gzip
import hashlib
import html as html_mod
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

API = "https://adminrules.utah.gov/api"
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "corpus" / "admin-rules"
MANIFEST = ROOT / "corpus" / "MANIFEST-admin-rules.tsv"
# Rules the corpus holds that the current index no longer lists. Written only by a full refresh,
# since a partial one does not see the whole index. See record_not_current().
NOT_CURRENT = ROOT / "corpus" / "admin-rules-not-current.tsv"
NOT_CURRENT_HEADER = "rule\tname\tlast_effective\tlast_retrieved\tfirst_seen_absent\tnote"
NOT_CURRENT_NOTE = (
    "no apparent force at present: absent from the official index of current rules; "
    "whether it was repealed, expired or renumbered is not confirmed"
)
UA = "bakobo-utah-id-law-research/1.0 (+https://github.com/bakobo/utah-id-law)"
DELAY = 0.3


def get(url: str, tries: int = 3) -> bytes:
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001 - retry anything transient
            if attempt == tries - 1:
                raise
            print(f"    retry {attempt + 1}/{tries - 1} after {exc}", file=sys.stderr)
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def to_text(raw: bytes) -> str:
    """Strip the RTF-derived markup, keeping block boundaries as newlines."""
    doc = raw.decode("utf-8", "replace")
    doc = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", doc, flags=re.S | re.I)
    doc = re.sub(r"</(div|p|tr|h[1-6]|li)>", "\n", doc, flags=re.I)
    doc = re.sub(r"<br\s*/?>", "\n", doc, flags=re.I)
    doc = re.sub(r"<[^>]+>", "", doc)
    doc = html_mod.unescape(doc)
    doc = doc.replace("\xa0", " ")
    doc = re.sub(r"[ \t]+", " ", doc)
    return re.sub(r"\n\s*\n+", "\n", doc).strip()


def index(prefixes: set[str] | None = None) -> list[dict]:
    """Enumerate current rules, agency by agency and title by title.

    With `prefixes` (e.g. {"R657"}), titles outside them are skipped before their rules are
    fetched, so a partial refresh costs one call per agency rather than one per title.
    Each rule is returned as the title API gives it, plus `_agency` and `_program` (the
    title's name without its "(R13)" suffix, which is what the manifest has always held).
    """
    rules = []
    for agency in json.loads(get(f"{API}/agency")):
        for title in json.loads(get(f"{API}/agencyTitles/{agency['agencyId']}")):
            # rulesCount is not trusted to skip a title: a stale zero would drop its rules.
            if prefixes and f"R{title['titleNumber']}" not in prefixes:
                continue
            program = re.sub(r"\s*\(R\d+\)\s*$", "", title.get("titleName") or "")
            for rule in json.loads(get(f"{API}/titleRules/{title['titleId']}")):
                ref = rule.get("ruleReference") or ""
                if prefixes and ref and ref.split("-")[0].upper() not in prefixes:
                    # The title's number is not trusted to speak for every rule it lists.
                    print(f"    skipping {ref or '(no reference)'}: listed under "
                          f"R{title['titleNumber']}", file=sys.stderr)
                    continue
                rule["_agency"] = agency.get("agencyName", "")
                rule["_program"] = program
                rules.append(rule)
            time.sleep(DELAY)
    return rules


def rule_html(rule: dict) -> tuple[str, bytes]:
    """The rule's URL and its HTML, decoded from the JSON envelope the site serves it in."""
    url = f"{API}/rule/{rule['ruleId']}/file/{rule['htmlName']}"
    content = json.loads(get(url)).get("fileContent")
    if not content:
        raise RuntimeError(f"{url}: response carried no fileContent")
    try:
        raw = base64.b64decode(content, validate=True)
    except ValueError as exc:
        raise RuntimeError(f"{url}: fileContent is not valid base64 ({exc})") from exc
    if not raw.strip():
        raise RuntimeError(f"{url}: fileContent decoded to nothing")
    return url, raw


def record_not_current(manifest_rows: dict[str, str], indexed: set[str], today: str) -> None:
    """Rewrite NOT_CURRENT: every stored rule the current index does not list.

    The fetcher never deletes a rule's text, because a rule that leaves the index may have been
    repealed, may have expired under the five-year review, or may have been renumbered, and the
    index does not say which. So the old text stays quotable, and this list is what tells a
    reader it has no apparent force. A rule that reappears in the index drops off the list, and
    one already listed keeps the date it was first seen absent.
    """
    first_seen = {}
    if NOT_CURRENT.exists():
        for line in NOT_CURRENT.read_text().splitlines()[1:]:
            cols = line.split("\t")
            if len(cols) >= 5:
                first_seen[cols[0]] = cols[4]
    out = []
    for ref, line in manifest_rows.items():
        if ref in indexed:
            continue
        cols = line.split("\t")
        out.append("\t".join(
            [ref, cols[1], cols[4], cols[6], first_seen.get(ref, today), NOT_CURRENT_NOTE]
        ))
    NOT_CURRENT.write_text(NOT_CURRENT_HEADER + "\n" + "".join(l + "\n" for l in out))
    if out:
        print(f"{len(out)} stored rule(s) absent from the current index; see {NOT_CURRENT.name}")


def main() -> None:
    wanted = {p.upper().rstrip("-") for p in sys.argv[1:]}
    OUT.mkdir(parents=True, exist_ok=True)

    rules = index(wanted or None)
    print(f"{len(rules)} current rules" + (f" in {', '.join(sorted(wanted))}" if wanted else ""))

    retrieved = date.today().isoformat()
    rows, total, failed = [], 0, 0
    for i, rule in enumerate(rules, 1):
        ref = rule.get("ruleReference") or ""
        if not ref:
            print(f"[{i}/{len(rules)}] rule {rule.get('ruleId')}: no ruleReference in index",
                  file=sys.stderr)
            failed += 1
            continue
        if not rule.get("htmlName"):
            print(f"[{i}/{len(rules)}] {ref}: no htmlName in index", file=sys.stderr)
            failed += 1
            continue
        try:
            url, raw = rule_html(rule)
        except Exception as exc:  # noqa: BLE001 - record the gap, keep going
            print(f"[{i}/{len(rules)}] {ref}: FAILED ({exc})", file=sys.stderr)
            failed += 1
            continue

        text = to_text(raw).encode("utf-8")
        if not text:
            print(f"[{i}/{len(rules)}] {ref}: HTML held no text; not stored", file=sys.stderr)
            failed += 1
            continue
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", ref)
        (OUT / f"{safe}.txt.gz").write_bytes(gzip.compress(text, 9))
        rows.append(
            (
                ref,
                rule.get("ruleName", "").replace("\t", " "),
                rule.get("_agency", "").replace("\t", " "),
                rule.get("_program", "").replace("\t", " "),
                # The new API zero-pads (05/18/2021); the manifest has always held 5/18/2021.
                re.sub(r"\b0(\d)", r"\1", rule.get("effectiveDateString") or ""),
                url,
                retrieved,
                str(len(text)),
                str(len(raw)),
                hashlib.sha256(raw).hexdigest(),
            )
        )
        total += len(text)
        if i % 50 == 0 or i == len(rules):
            print(f"[{i}/{len(rules)}] {ref} ({total:,} bytes so far)", flush=True)
        time.sleep(DELAY)

    # html_bytes/html_sha256 describe the ORIGINAL served HTML, not the stored text, so a
    # refetch can be verified against what we actually retrieved.
    header = (
        "rule\tname\tagency\tprogram\teffective\turl\tretrieved\t"
        "text_bytes\thtml_bytes\thtml_sha256"
    )
    existing = {}
    if MANIFEST.exists():
        for line in MANIFEST.read_text().splitlines()[1:]:
            if line.strip():
                existing[line.split("\t")[0]] = line
    for row in rows:
        existing[row[0]] = "\t".join(row)

    def sort_key(ref: str) -> tuple[int, int, str]:
        m = re.match(r"R(\d+)-(\d+)", ref)
        return (int(m.group(1)), int(m.group(2)), ref) if m else (10**9, 0, ref)

    MANIFEST.write_text(
        header + "\n" + "\n".join(existing[k] for k in sorted(existing, key=sort_key)) + "\n"
    )
    ordered = {k: existing[k] for k in sorted(existing, key=sort_key)}
    if not wanted:
        indexed = {r.get("ruleReference") for r in rules if r.get("ruleReference")}
        record_not_current(ordered, indexed, retrieved)
    print(f"\n{total:,} bytes fetched, {failed} failed; manifest has {len(existing)} rules")
    if failed:
        # A failed rule keeps its previous text and manifest row, so the run must not
        # read as a clean refresh: the rules named above on stderr are stale or missing.
        print(f"{failed} rule(s) were not refreshed and still carry their previous text",
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
