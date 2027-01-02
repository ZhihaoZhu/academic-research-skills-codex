"""Offline tests for the post-retrieval source selection step."""
import hashlib
from http.client import IncompleteRead
import importlib.util
import json
from pathlib import Path
import subprocess
from urllib.error import HTTPError

import pytest

pytest.importorskip("yaml")
SCRIPT = Path(__file__).resolve().parents[1] / "scripts/prepare_paper_sources.py"
spec = importlib.util.spec_from_file_location("paper_sources", SCRIPT)
src = importlib.util.module_from_spec(spec)
spec.loader.exec_module(src)
PAPER = dict(title="A Study of Agents", abstract="Public abstract", abstract_id="X_y-12@OpenReview",
             filepath="Paper_summary/ICLR2024/agents.md")
URL = "https://openreview.net/pdf?id=X_y-12"


def prepare(tmp_path, *rows, **kwargs):
    return src.prepare({"finalists": list(rows or (PAPER,))}, tmp_path, tmp_path / "evidence", **kwargs)


@pytest.fixture
def note(tmp_path):
    path = tmp_path / PAPER["filepath"]
    path.parent.mkdir(parents=True)
    return path


@pytest.fixture
def pdf(monkeypatch):
    calls = []

    def download(url, dest):
        calls.append(url)
        dest.write_bytes(b"%PDF-1.7\nfixture\n%%EOF")
        return url

    def inspect(path, title):
        return ({"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "verdict": "PASS"},
                [title + "\nAbstract\n" + "text " * 130, "Methods\nFull method text."])

    monkeypatch.setattr(src, "download", download)
    monkeypatch.setattr(src, "inspect_pdf", inspect)
    return calls


@pytest.mark.parametrize("ref,url", [
    ("X_y-12@OpenReview", URL),
    ("https://openreview.net/forum?id=X_y-12", URL),
    ("2021.acl-long.1", "https://aclanthology.org/2021.acl-long.1.pdf"),
    ("2023.acl-long.237@ACL", "https://aclanthology.org/2023.acl-long.237.pdf"),
    ("abdolshah21a@v139@PMLR", "https://proceedings.mlr.press/v139/abdolshah21a/abdolshah21a.pdf"),
    ("http://proceedings.mlr.press/v139/du21e.html", "https://proceedings.mlr.press/v139/du21e/du21e.pdf"),
    ("20-1321@v24@JMLR", "https://www.jmlr.org/papers/volume24/20-1321/20-1321.pdf"),
    ("Lee_Test@ICCV2023@CVF", "https://openaccess.thecvf.com/content/ICCV2023/papers/Lee_Test_ICCV_2023_paper.pdf"),
    ("4@2024@ECCV", "https://www.ecva.net/papers/eccv_2024/papers_ECCV/papers/00004.pdf"),
    ("19@2022@ECCV", None),
    ("http://arxiv.org/abs/2403.07969v2", "https://arxiv.org/pdf/2403.07969v2"),
    ("https://proceedings.neurips.cc/paper_files/paper/2022/hash/abc-Abstract-Conference.html",
     "https://proceedings.neurips.cc/paper_files/paper/2022/file/abc-Paper-Conference.pdf"),
    ("https://proceedings.iclr.cc/paper_files/paper/2024/hash/abc-Abstract-Conference.html",
     "https://proceedings.iclr.cc/paper_files/paper/2024/file/abc-Paper-Conference.pdf"),
])
def test_identifiers(ref, url):
    assert src.pdf_url(ref) == url


@pytest.mark.parametrize("link", [
    "file:///etc/passwd", "https://arxiv.org.evil.test/paper.pdf", "https://example.org/a.pdf",
    "https://127.0.0.1/a.pdf", "https://openreview.net@evil.test/pdf?id=abc",
    "https://openreview.net/pdf?id=abc&token=unused", "https://aclanthology.org/../a.pdf",
])
def test_untrusted_sources_and_redirects(link):
    assert not src.urls({"pdf_url": link}, None)
    with pytest.raises(ValueError, match="untrusted redirect"):
        src.SafeRedirect().redirect_request(None, None, 302, "redirect", {}, link)


def test_summary_wins_even_with_download_link(tmp_path, note, pdf):
    original = '---\ntitle: "A Study of Agents"\n---\n# A Study of Agents\nMethod description'
    note.write_text(original)
    row, = prepare(tmp_path, PAPER, PAPER)
    assert row["kind"] == "summary" and row["text"] == str(note)
    assert row["filepath"] == PAPER["filepath"] and not pdf
    assert note.read_text() == original


@pytest.mark.parametrize("body", [
    "", "# A Study of Agents\nTODO", "---\ntitle: A Study of Agents\n---\n",
    "---\ntitle: A Study of Agents\n---\n# Another Paper\nText", "# Wrong Title\nSomething",
    "---\ntitle: [broken\n---\ntext", "# A Study of Agents",
])
def test_invalid_summary_recovers_original(tmp_path, note, pdf, body):
    note.write_text(body)
    result, = prepare(tmp_path)
    assert result["kind"] == "original_pdf" and result["warnings"]
    assert result["preflight"] == "PASS" and pdf == [URL]
    assert "Full method text" in Path(result["text"]).read_text()
    assert note.read_text() == body


def test_no_summary_directory_and_offline_cache(tmp_path, pdf):
    row, = prepare(tmp_path, offline=True)
    assert row["kind"] == "abstract_only" and not pdf
    row, = prepare(tmp_path)
    assert row["kind"] == "original_pdf" and not row["cached"]
    assert not (tmp_path / "Paper_summary").exists()
    copy, = prepare(tmp_path, offline=True)
    assert copy["cached"] and pdf == [URL] and copy["sha256"] == row["sha256"]
    Path(row["text"]).write_text("tampered")
    assert prepare(tmp_path, offline=True)[0]["kind"] == "abstract_only"


def test_corrupt_cache_does_not_abort_remaining_candidates(tmp_path, pdf):
    row, = prepare(tmp_path)
    meta = Path(row["pdf"]).parent / "source.json"
    for malformed in ([], {"files": {}}, {"files": {"../../secret": "bad"}}):
        meta.write_text(json.dumps(malformed))
        a, b = prepare(tmp_path, PAPER, dict(PAPER, filepath="Paper_summary/b.md", abstract_id="b@OpenReview"))
        assert (a["kind"], b["kind"]) == ("abstract_only", "original_pdf")


def test_escape_and_conflicting_titles(tmp_path, note, pdf):
    outside = tmp_path / "external.md"
    outside.write_text("# A Study of Agents\nExternal material")
    note.symlink_to(outside)
    for key in [str(outside), "Paper_summary/../external.md", PAPER["filepath"]]:
        row, = prepare(tmp_path, dict(PAPER, filepath=key))
        assert row["kind"] == "abstract_only" and "text" not in row
    data = {"finalists": [PAPER], "conflicting_titles": [PAPER["filepath"]]}
    row, = src.prepare(data, tmp_path, tmp_path / "evidence")
    assert "conflicting index titles" in row["warnings"] and not pdf
    with pytest.raises(ValueError):
        src.prepare(data, tmp_path, note.parent)


def test_title_lookup_retry_and_no_abstract(tmp_path, pdf):
    paper = dict(PAPER, abstract=None, abstract_id=None)
    row, = prepare(tmp_path, paper)
    assert row["kind"] == "unranked" and row["needs_lookup"]
    row, = prepare(tmp_path, paper, links={paper["filepath"]: URL})
    assert row["kind"] == "original_pdf" and row["filepath"] == paper["filepath"]


def test_rate_limit_and_failure_isolation(tmp_path, pdf, monkeypatch):
    prepare(tmp_path)
    failed = dict(PAPER, abstract_id="failed@OpenReview", filepath="Paper_summary/b.md")
    later = dict(PAPER, abstract_id="later@OpenReview", filepath="Paper_summary/c.md")
    other = dict(PAPER, abstract_id="2401.10000", filepath="Paper_summary/d.md")
    def fetch(url, path):
        pdf.append(url)
        if "arxiv" in url:
            raise IncompleteRead(b"short")
        raise HTTPError(url, 429, "slow down", {}, None)
    monkeypatch.setattr(src, "download", fetch)
    rows = prepare(tmp_path, failed, PAPER, later, other)
    assert [row["kind"] for row in rows] == ["abstract_only", "original_pdf", "abstract_only", "abstract_only"]
    assert rows[1]["cached"] and len(pdf) == 3
    assert "host on cooldown" in rows[2]["warnings"]


@pytest.mark.parametrize("text", ["A Different Study", "Wrong Paper\nAbstract\nA Study of Agents", ""])
def test_first_page_title(text):
    assert src.heading_matches(PAPER["title"], "Published at ICLR\nA STUDY\nOF AGENTS\nAuthor")
    assert not src.heading_matches(PAPER["title"], text)


def test_reject_html_and_unreadable_files(tmp_path):
    path = tmp_path / "test.pdf"
    path.write_bytes(b"<html>Not a PDF</html>")
    with pytest.raises(ValueError, match="not a PDF"):
        src.inspect_pdf(path, PAPER["title"])


def test_pdf_extraction_and_structural_verdict(monkeypatch, tmp_path):
    file = tmp_path / "paper.pdf"
    file.write_bytes(b"%PDF-1.7\nfixture")
    monkeypatch.setattr(src.shutil, "which", lambda _: "/bin/pdftotext")
    content = b"A Study of Agents\n" + b"Body " * 150 + b"\fMethods and limitations.\f"
    def process(cmd, **kwargs):
        data = json.dumps({"verdict": verdict, "reader_page_count": 2}).encode()
        return subprocess.CompletedProcess(cmd, 0, stdout=content if cmd[0] == "pdftotext" else data)
    monkeypatch.setattr(src.subprocess, "run", process)
    for verdict in ["PASS", "UNAVAILABLE"]:
        sidecar, pages = src.inspect_pdf(file, PAPER["title"])
        assert sidecar["verdict"] == verdict and len(pages) == 2
        with pytest.raises(ValueError, match="mismatched"):
            src.inspect_pdf(file, "Unrelated title")
    verdict = "FAIL"
    with pytest.raises(ValueError, match="preflight failed"):
        src.inspect_pdf(file, PAPER["title"])


@pytest.mark.parametrize("venue,catalog,pdf_url", [
    ("ICLR2024", '<a title="paper title" href="/paper_files/paper/2024/hash/' + "a"*32 +
     '-Abstract-Conference.html">A Study of Agents</a>', "https://proceedings.iclr.cc"),
    ("NeurIPS2024", '<a href="/paper_files/paper/2024/hash/' + "b"*32 +
     '-Abstract-Conference.html">A Study of Agents</a>', "https://proceedings.neurips.cc"),
    ("ECCV2022", "<a href=papers/eccv_2022/papers_ECCV/html/19_ECCV_2022_paper.php>\n"
     "A Study of Agents</a>\n</dt><dd>Authors</dd>\n"
     "<dd>[<a href='papers/eccv_2022/papers_ECCV/papers/136610001.pdf'>pdf</a>]",
     "https://www.ecva.net"),
])
def test_catalog_recovers_unreachable_id_and_reuses_offline(tmp_path, monkeypatch, pdf, venue, catalog, pdf_url):
    requests = []

    def fetch(url, path):
        requests.append(url)
        path.write_text(catalog)

    original = src.download

    def download(url, path):
        if url == URL:
            raise HTTPError(url, 403, "restricted", {}, None)
        return original(url, path)

    monkeypatch.setattr(src, "fetch", fetch)
    monkeypatch.setattr(src, "download", download)
    paper = dict(PAPER, venue=venue)
    row, = prepare(tmp_path, paper)
    assert row["kind"] == "original_pdf" and row["url"].startswith(pdf_url)
    assert "HTTP 403" in str(row["warnings"])
    again, = prepare(tmp_path, paper, offline=True)
    assert again["cached"] and len(requests) == 1 and len(pdf) == 1


def test_ambiguous_proceedings_match_is_unresolved():
    index = src.catalog_url("ICLR2024")
    html = "".join(f'<a href="/paper_files/paper/2024/hash/{c*32}-Abstract-Conference.html">Same title</a>'
                   for c in "ab")
    assert src.catalog_entries(index, html)[("ICLR2024", "sametitle")] is None


def test_short_heading_requires_matching_full_metadata(tmp_path, note, pdf):
    full = "An Investigation of Transfer: A New Method for Language Agents"
    note.write_text(f"---\ntitle: {json.dumps(full)}\n---\n# An Investigation of Transfer (AIT)\nEvidence")
    row, = prepare(tmp_path, dict(PAPER, title=full))
    assert row["kind"] == "summary" and not pdf
    other, = prepare(tmp_path, dict(PAPER, title="An Investigation of Transfer: A Different Method"))
    assert other["kind"] == "original_pdf" and pdf == [URL]
