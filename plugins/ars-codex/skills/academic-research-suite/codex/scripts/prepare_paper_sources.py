#!/usr/bin/env python3
"""Prepare evidence for a fused local shortlist. Never edit the library or invoke a model."""
import argparse
import hashlib
from html import unescape
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

import yaml

PREFLIGHT = Path(__file__).resolve().parents[2] / "ars/scripts/pdf_read_preflight.py"
MAX_BYTES = 64 * 1024 * 1024
HOSTS = {
    "aclanthology.org", "proceedings.mlr.press", "openreview.net", "arxiv.org",
    "openaccess.thecvf.com", "www.ecva.net", "proceedings.neurips.cc",
    "papers.neurips.cc", "proceedings.iclr.cc", "jmlr.org", "www.jmlr.org",
    "ojs.aaai.org",
}


def normalized(text):
    """Join wrapped and hyphenated titles, preserving letters and numbers."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if c.isalnum())


def heading_matches(title, page):
    key = normalized(title)
    lines = []
    for line in page.splitlines():
        if len(lines) == 18 or re.match(r"^\s*(?:\d+[. ]+)?(?:abstract|introduction|references)\b",
                                        line, re.IGNORECASE):
            break
        if line.strip():
            lines.append(normalized(line))
    # A mention in the abstract or references is not a title match.
    return bool(key) and any("".join(lines[i:j]) == key
                             for i in range(len(lines)) for j in range(i + 1, min(i + 7, len(lines)) + 1))


def summary(root, paper):
    path = Path(paper["filepath"])
    folder = root / "Paper_summary"
    if (path.is_absolute() or ".." in path.parts or path.parts[:1] != ("Paper_summary",)
            or path.suffix.lower() != ".md" or folder.is_symlink()):
        return None, "unsafe filepath"
    try:
        file = (root / path).resolve()
        if folder not in file.parents:
            return None, "unsafe filepath"
        if not file.is_file():
            return None, "missing note"
        body = file.read_text(encoding="utf-8-sig").strip()
        title = None
        if body.startswith("---\n"):
            parts = re.split(r"(?m)^---[ \t]*$", body, maxsplit=2)
            if len(parts) != 3:
                return None, "malformed frontmatter"
            metadata = yaml.safe_load(parts[1])
            title = metadata.get("title") if isinstance(metadata, dict) else None
            body = parts[2].strip()
        first, _, rest = body.partition("\n")
        if first.startswith("# "):
            heading = first[2:].strip()
            if title and normalized(heading) != normalized(paper["title"]):
                # Vault notes often shorten a verified full frontmatter title and append an acronym.
                short = re.sub(r"\s+\([\w.-]{2,20}\)$", "", heading)
                prefix = normalized(short)
                if len(prefix) < 16 or not normalized(paper["title"]).startswith(prefix):
                    return None, "conflicting note heading"
            title = title or heading
            body = rest.strip()
        if not body or normalized(body) in {"", "todo", "tbd", "pending", "placeholder", "comingsoon"}:
            return None, "empty note"
        if not isinstance(title, str) or not normalized(title) or normalized(title) != normalized(paper["title"]):
            return None, "unverified note title"
        return str(file), None
    except (OSError, ValueError, RuntimeError, yaml.YAMLError):
        return None, "unreadable note"


def allowed(url):
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc not in HOSTS or parts.fragment
                or re.search(r"[\s\\\x00-\x1f\x7f]", url)
                or ".." in unquote(parts.path).split("/")):
            return False
        if parts.netloc == "openreview.net":
            return parts.path == "/pdf" and bool(re.fullmatch(r"id=[\w-]+", parts.query))
        if parts.netloc == "arxiv.org":
            return not parts.query and bool(re.fullmatch(r"/pdf/[0-9]{4}\.\d{4,5}(?:v\d+)?(?:\.pdf)?", parts.path))
        return not parts.query and parts.path.endswith(".pdf")
    except ValueError:
        return False


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed(newurl):
            raise ValueError("untrusted redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def pdf_url(ref):
    """Normalize only known scholarly IDs and public paper links. Never derive URLs from filenames."""
    if not isinstance(ref, str):
        return None
    ref = ref.strip()
    if m := re.fullmatch(r"([\w-]+)@OpenReview", ref):
        return f"https://openreview.net/pdf?id={m[1]}"
    if m := re.fullmatch(r"([\w-]+)@(v\d+)@PMLR", ref):
        return f"https://proceedings.mlr.press/{m[2]}/{m[1]}/{m[1]}.pdf"
    if m := re.fullmatch(r"([\w-]+)@v(\d+)@JMLR", ref):
        return f"https://www.jmlr.org/papers/volume{m[2]}/{m[1]}/{m[1]}.pdf"
    if m := re.fullmatch(r"(\d{4}\.[\w.-]+\.\d+|[A-Z]\d\d-\d+)(?:@ACL)?", ref):
        return f"https://aclanthology.org/{m[1]}.pdf"
    if m := re.fullmatch(r"([\w.-]+)@((?:CVPR|ICCV)\d{4})@CVF", ref):
        return f"https://openaccess.thecvf.com/content/{m[2]}/papers/{m[1]}_{m[2][:-4]}_{m[2][-4:]}_paper.pdf"
    if m := re.fullmatch(r"(\d{1,5})@2024@ECCV", ref):
        return f"https://www.ecva.net/papers/eccv_2024/papers_ECCV/papers/{m[1].zfill(5)}.pdf"
    if m := re.fullmatch(r"(?:arXiv:|https?://arxiv\.org/(?:abs|pdf)/)?(\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?", ref):
        return f"https://arxiv.org/pdf/{m[1]}"
    if m := re.fullmatch(r"https?://openreview\.net/(?:forum|pdf)\?id=([\w-]+)", ref):
        return f"https://openreview.net/pdf?id={m[1]}"
    if m := re.fullmatch(r"https?://proceedings\.mlr\.press/(v\d+)/([\w-]+)\.html", ref):
        return pdf_url(f"{m[2]}@{m[1]}@PMLR")
    if m := re.fullmatch(r"https?://aclanthology\.org/([\w.-]+)/?", ref):
        return pdf_url(m[1]) if not m[1].endswith(".pdf") else f"https://aclanthology.org/{m[1]}"
    url = re.sub("^http://", "https://", ref)
    if url.startswith(("https://proceedings.neurips.cc/", "https://papers.neurips.cc/",
                       "https://proceedings.iclr.cc/")):
        url = url.replace("/hash/", "/file/").replace("-Abstract", "-Paper").replace(".html", ".pdf")
    return url if allowed(url) and url.endswith(".pdf") else None


def urls(paper, override):
    refs = [paper.get(k) for k in ("pdf_url", "pdf", "url", "paper_url", "abstract_id", "arxiv_id")]
    if paper.get("openreview_id"):
        refs.append(str(paper["openreview_id"]) + "@OpenReview")
    choices = dict.fromkeys(url for ref in refs if (url := pdf_url(ref)) and allowed(url))
    ordered = sorted(choices, key=lambda url: url.startswith("https://arxiv.org/"))
    # A verified alternative from a second pass takes priority over previously failed links.
    alternate = pdf_url(override)
    if alternate and allowed(alternate):
        return [alternate] + [url for url in ordered if url != alternate]
    return ordered


def catalog_url(venue):
    match = re.fullmatch(r"(ICLR|NeurIPS|ECCV)(20[0-9]{2})", str(venue))
    if not match:
        return None
    if match[1] == "ECCV":
        return "https://www.ecva.net/papers.php"
    return f"https://proceedings.{match[1].lower()}.cc/paper_files/paper/{match[2]}"


def catalog_entries(catalog, html):
    """Keep only exact, unambiguous venue/year and title matches."""
    entries = {}
    if catalog == "https://www.ecva.net/papers.php":
        records = re.findall(
            r"""<a href=['"]?papers/eccv_(\d{4})/[^>]+>\s*([^<]+)</a>\s*</dt><dd>[^<]*</dd>"""
            r"""\s*<dd>\[<a href=['"](papers/eccv_\1/[^'"]+\.pdf)['"]>pdf</a>""", html)
        links = (("ECCV" + year, title, "https://www.ecva.net/" + link) for year, title, link in records)
    else:
        host = urlsplit(catalog).netloc
        year = catalog.rsplit("/", 1)[-1]
        name = "ICLR" if host == "proceedings.iclr.cc" else "NeurIPS"
        records = re.findall(
            r'href="(/paper_files/paper/' + year + r'/hash/[a-f0-9]{32}-Abstract(?:-Conference)?\.html)"'
            r'[^>]*>([^<]+)</a>', html)
        links = ((name + year, title, pdf_url("https://" + host + link)) for link, title in records)
    for venue, title, url in links:
        key = (venue, normalized(unescape(title)))
        if url and allowed(url):
            entries[key] = url if entries.get(key, url) == url else None
    return entries


def proceedings(paper, catalogs, work, offline):
    venue = paper.get("venue")
    url = catalog_url(venue)
    if not url:
        return None
    if url not in catalogs:
        catalogs[url] = {}  # Do not retry an unavailable catalog for every candidate.
        file = work / (hashlib.sha256(url.encode()).hexdigest() + ".html")
        if file.is_symlink():
            raise ValueError("linked proceedings cache")
        if not file.exists() and not offline:
            with tempfile.TemporaryDirectory(dir=work) as tmp:
                page = Path(tmp) / "catalog.html"
                fetch(url, page)
                page.replace(file)
        if file.is_file() and file.stat().st_size <= MAX_BYTES:
            catalogs[url] = catalog_entries(url, file.read_text(encoding="utf-8"))
    return catalogs[url].get((venue, normalized(paper["title"])))


def download(url, path):
    if not allowed(url):
        raise ValueError("untrusted PDF URL")
    return fetch(url, path)


def fetch(url, path):
    req = Request(url, headers={"User-Agent": "ARS-Codex/1.0 (academic paper retrieval)"})
    with build_opener(SafeRedirect()).open(req, timeout=30) as response:
        if response.geturl() != url and not allowed(response.geturl()):
            raise ValueError("untrusted final URL")
        with path.open("wb") as out:
            while chunk := response.read(128 * 1024):
                if out.tell() + len(chunk) > MAX_BYTES:
                    raise ValueError("response over 64 MiB")
                out.write(chunk)
        length = response.headers.get("Content-Length")
        if length and path.stat().st_size != int(length):
            raise ValueError("incomplete download")
        return response.geturl()


def inspect_pdf(path, title):
    with path.open("rb") as stream:
        if stream.read(5) != b"%PDF-":
            raise ValueError("response is not a PDF")
    check = subprocess.run([sys.executable, "-B", str(PREFLIGHT), str(path)],
                           capture_output=True, check=True, timeout=60)
    sidecar = json.loads(check.stdout)
    if sidecar["verdict"] not in ("PASS", "UNAVAILABLE"):
        raise ValueError("PDF structural preflight failed")
    if shutil.which("pdftotext"):
        proc = subprocess.run(["pdftotext", "-enc", "UTF-8", str(path), "-"],
                              capture_output=True, check=True, timeout=60)
        pages = proc.stdout.decode().removesuffix("\f").split("\f")
    else:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
        try:
            pages = [page.extract_text() or "" for page in PdfReader(path).pages]
        except PyPdfError as exc:
            raise ValueError("PDF text extraction failed") from exc
    if not pages or not heading_matches(title, pages[0]):
        raise ValueError("first-page title missing or mismatched")
    if len("".join(pages).strip()) < 500 or (len(pages) > 1 and not any(p.strip() for p in pages[1:])):
        raise ValueError("insufficient extractable text")
    if sidecar["verdict"] == "PASS" and len(pages) != sidecar["reader_page_count"]:
        raise ValueError("extracted page count differs from preflight")
    return sidecar, pages


def materialize(work, paper, url, offline):
    """Cache a verified paper per URL. Recheck identity and bytes before reuse."""
    dest = work / hashlib.sha256(url.encode()).hexdigest()
    if dest.is_symlink():
        raise ValueError("linked cache entry")
    files = ("paper.pdf", "text.txt", "preflight.json")
    if dest.exists():
        for name in ("source.json", *files):
            if (dest / name).is_symlink() or not (dest / name).is_file():
                raise ValueError("invalid cache entry")
        meta = json.loads((dest / "source.json").read_text(encoding="utf-8"))
        if (not isinstance(meta, dict) or not isinstance(meta.get("files"), dict)
                or set(meta["files"]) != set(files) or meta["url"] != url
                or meta["title"] != normalized(paper["title"])
                or not allowed(meta["resolved_url"]) or meta["preflight"] not in ("PASS", "UNAVAILABLE")
                or any(hashlib.sha256((dest / name).read_bytes()).hexdigest() != meta["files"][name]
                       for name in files)):
            raise ValueError("cached paper mismatch")
        sidecar = json.loads((dest / "preflight.json").read_text(encoding="utf-8"))
        if (not isinstance(sidecar, dict) or sidecar["verdict"] != meta["preflight"]
                or sidecar["sha256"] != meta["files"]["paper.pdf"]):
            raise ValueError("cached preflight mismatch")
        return meta, dest, True
    if offline:
        raise ValueError("not cached")
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        folder = Path(tmp)
        pdf = folder / "paper.pdf"
        final = download(url, pdf)
        sidecar, pages = inspect_pdf(pdf, paper["title"])
        sidecar["file"] = "paper.pdf"
        (folder / "preflight.json").write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
        (folder / "text.txt").write_text("\f".join(pages), encoding="utf-8")
        meta = dict(url=url, resolved_url=final, title=normalized(paper["title"]),
                    preflight=sidecar["verdict"], pages=len(pages),
                    blank_pages=[i for i, page in enumerate(pages, 1) if not page.strip()],
                    files={f: hashlib.sha256((folder / f).read_bytes()).hexdigest()
                           for f in files})
        (folder / "source.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        folder.rename(dest)
    return meta, dest, False


def prepare(shortlist, root, work, links=None, offline=False):
    root = root.resolve(strict=True)
    work = work.resolve()
    for protected in (root / "Paper_summary", root / "pipeline_artifacts"):
        if work == root or work.is_relative_to(protected.resolve()):
            raise ValueError("use a separate project evidence directory")
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    blocked, seen, sources, catalogs = set(), set(), [], {}
    for paper in shortlist["finalists"]:
        key = paper["filepath"]
        if key in seen:
            continue
        seen.add(key)
        item = dict(filepath=key, title=paper["title"], warnings=[])
        sources.append(item)
        note, reason = summary(root, paper)
        if key in shortlist.get("conflicting_titles", []):
            reason = "conflicting index titles"
        if not reason:
            item.update(kind="summary", text=note)
            continue
        item["warnings"].append(reason)
        lookup = reason not in ("unsafe filepath", "conflicting index titles")
        if lookup:
            candidates = urls(paper, (links or {}).get(key))
            # Resolve the venue index lazily, only after direct paper links fail.
            for url in [*candidates, None]:
                try:
                    if url is None:
                        catalog = catalog_url(paper.get("venue"))
                        host = urlsplit(catalog).hostname if catalog else None
                        url = proceedings(paper, catalogs, work, offline or host in blocked)
                        if not url or url in candidates:
                            if not candidates:
                                item["warnings"].append("no recognized PDF link")
                            continue
                    host = urlsplit(url).hostname
                    meta, dest, hit = materialize(work, paper, url, offline or host in blocked)
                    item.update(kind="original_pdf", url=url, resolved_url=meta["resolved_url"],
                                pdf=str(dest / "paper.pdf"), text=str(dest / "text.txt"),
                                sha256=meta["files"]["paper.pdf"], pages=meta["pages"],
                                preflight=meta["preflight"], sidecar=str(dest / "preflight.json"),
                                blank_pages=meta["blank_pages"], cached=hit)
                    break
                except HTTPError as exc:
                    if exc.code in (429, 503):
                        blocked.add(host)
                    item["warnings"].append(f"HTTP {exc.code} from {host}")
                except (ValueError, TypeError, OSError, KeyError, HTTPException, ImportError, subprocess.SubprocessError) as exc:
                    item["warnings"].append("host on cooldown" if host in blocked else str(exc))
        if "kind" not in item:
            abstract = paper.get("abstract")
            item["kind"] = "abstract_only" if isinstance(abstract, str) and abstract.strip() else "unranked"
            item["needs_lookup"] = not offline and lookup
    return sources


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("shortlist", type=Path, help="JSON output of local_retrieval.py")
    parser.add_argument("--root", type=Path, default=os.getenv("ARS_LOCAL_LIBRARY_ROOT")
                        or Path.home() / "Documents" / "Obsidian Vault Local")
    parser.add_argument("--work-dir", type=Path, required=True, help="Private evidence cache outside library inputs")
    parser.add_argument("--links", type=Path, help="JSON map of exact filepaths to verified public PDF links")
    parser.add_argument("--offline", action="store_true", help="Use local notes and existing PDF cache only")
    args = parser.parse_args()
    os.umask(0o077)
    result = prepare(json.loads(args.shortlist.read_bytes()), args.root.expanduser(),
                     args.work_dir.expanduser(), json.loads(args.links.read_bytes()) if args.links else {},
                     args.offline)
    print(json.dumps(result, ensure_ascii=False, indent=2))
