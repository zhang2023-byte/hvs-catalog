"""Verify preparation selection, reports, progress, and offline entry points."""

import csv
import json
from unittest.mock import ANY, create_autospec

import pytest
from pypdf import PdfWriter

from hvs_catalog import prepare
from hvs_catalog.cli import main
from hvs_catalog.storage import PreparedMetadata

PAPER = "2401.00001"
OTHER = "2401.00002"


def batch(discovery_complete=True):
    return {
        "batch_id": "sample",
        "discovery_complete": discovery_complete,
        "papers": [
            {
                "arxiv_id": PAPER,
                "download": {"state": "downloaded"},
                "preparation": {"state": "finished"},
            },
            {
                "arxiv_id": OTHER,
                "download": {"state": "pending"},
                "preparation": {"state": "failed"},
            },
        ],
    }


def write_reports(manifest, output_dir):
    manifest_path = output_dir / "manifest.json"
    list_path = output_dir / "list.csv"
    manifest_path.write_text(json.dumps(manifest))
    with list_path.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["arxiv_id", "issue"])
        for paper in manifest["papers"]:
            issue = paper.get("issue")
            writer.writerow([paper["arxiv_id"], json.dumps(issue) if issue else ""])
    return manifest_path, list_path


def test_discover_progress_export_and_incomplete_exit(tmp_path, monkeypatch, capsys):
    ws = create_autospec(prepare.PrepareWorkspace, instance=True)
    monkeypatch.setattr(prepare, "PrepareWorkspace", lambda root: ws)
    output = tmp_path / "reports"
    paths = (output / "manifest.json", output / "list.csv")
    ws.export_reports.side_effect = lambda batch_id, *, output_dir: write_reports(
        batch(False), output_dir
    )

    def discover(batch_id, *, max_queries, progress):
        assert (batch_id, max_queries) == ("sample", 1)
        progress({"stage": "discover", "current": 1, "total": 2, "state": "started"})
        return batch(False)

    ws.discover.side_effect = discover
    assert (
        main(
            [
                "prepare",
                "discover",
                "--root",
                str(tmp_path),
                "--batch",
                "sample",
                "--max-queries",
                "1",
                "--output",
                str(output),
            ]
        )
        == 3
    )
    assert ws.export_reports.call_args.args == ("sample",)
    assert ws.export_reports.call_args.kwargs["output_dir"].parent == output
    out, err = capsys.readouterr()
    assert json.loads(out)["reports"] == {
        "manifest": str(paths[0]),
        "list": str(paths[1]),
    }
    assert "Discover" in err and "1/2" in err
    assert err.splitlines()[-1].startswith("Error: ")


@pytest.mark.parametrize(
    ("action", "method"), [("download", "download_batch"), ("parse", "parse_batch")]
)
def test_batch_subset_ignores_unselected_unready_papers(
    tmp_path, monkeypatch, capsys, action, method
):
    ws = create_autospec(prepare.PrepareWorkspace, instance=True)
    ws.mineru_state_dir = tmp_path / "mineru"
    monkeypatch.setattr(prepare, "PrepareWorkspace", lambda root, **kwargs: ws)
    ws.get_manifest.return_value = batch()
    handler = getattr(ws, method)
    handler.return_value = batch()
    arguments = ["prepare", action, "--root", str(tmp_path), "--batch", "sample"]
    if action == "parse":
        arguments += ["--retry-failed"]
    assert main([*arguments, "--id", PAPER]) == 0
    assert handler.call_args.kwargs["identifiers"] == [PAPER]
    assert callable(handler.call_args.kwargs["progress"])
    if action == "parse":
        assert handler.call_args.kwargs["retry_failed"] is True
    assert json.loads(capsys.readouterr().out)["batch_id"] == "sample"
    assert main(arguments) == 3
    assert "Error: " in capsys.readouterr().err

    ws.get_manifest.return_value = batch(False)
    handler.reset_mock()
    assert main(arguments) == 3
    handler.assert_not_called()


def test_direct_download_sends_each_id_and_exports_json(tmp_path, monkeypatch, capsys):
    ws = create_autospec(prepare.PrepareWorkspace, instance=True)
    monkeypatch.setattr(prepare, "PrepareWorkspace", lambda root: ws)

    def download(identifier):
        return PreparedMetadata(
            arxiv_id=identifier.removesuffix("v2"),
            arxiv_version="v2",
            title="Étoile",
            authors=["Example"],
            pdf_sha256="1" * 64,
            origin={},
        )

    ws.download_paper.side_effect = download
    out_dir = tmp_path / "reports"
    assert (
        main(
            [
                "prepare",
                "download",
                "--root",
                str(tmp_path),
                "--id",
                PAPER + "v2",
                "--id",
                OTHER,
                "--output",
                str(out_dir),
            ]
        )
        == 0
    )
    assert [call.args[0] for call in ws.download_paper.call_args_list] == [
        PAPER + "v2",
        OTHER,
    ]
    out, err = capsys.readouterr()
    assert "Étoile" in out and "Download 2/2" in err
    exported = out_dir / "manifest.json"
    payload = json.loads(out)
    assert payload.pop("reports") == {"manifest": str(exported)}
    assert json.loads(exported.read_text()) == payload
    assert payload["format_version"] == 1


def test_direct_parse_passes_credentials_lazily_and_suppresses_raw_errors(
    tmp_path, monkeypatch, capsys
):
    ws = create_autospec(prepare.PrepareWorkspace, instance=True)
    ws.mineru_state_dir = tmp_path / "mineru-state"
    factory = create_autospec(prepare.PrepareWorkspace, return_value=ws)
    mineru = create_autospec(prepare.MinerUClient)
    monkeypatch.setattr(prepare, "PrepareWorkspace", factory)
    monkeypatch.setattr(prepare, "MinerUClient", mineru)
    sentinel = "test-key-should-never-appear"
    ws.parse_papers.return_value = {
        PAPER: prepare.MinerUError(
            f"MinerU API HTTP 401 token={sentinel}\nunsafe detail"
        )
    }
    credential_path = tmp_path / "api-key"
    assert (
        main(
            [
                "prepare",
                "parse",
                "--root",
                str(tmp_path),
                "--id",
                PAPER,
                "--api-key-file",
                str(credential_path),
                "--retry-failed",
            ]
        )
        == 3
    )
    mineru.assert_called_once_with(
        ws.mineru_state_dir, env_file=None, api_key_file=credential_path, http=ANY
    )
    ws.parse_papers.assert_called_once_with([PAPER], retry_failed=True)
    assert factory.call_args.kwargs == {"mineru": mineru.return_value}
    out, err = capsys.readouterr()
    assert sentinel not in out + err and "unsafe detail" not in out + err
    paper_entry = json.loads(out)["papers"][0]
    assert paper_entry["state"] == "failed"
    assert paper_entry["error"] == "MinerU API HTTP 401 token=[REDACTED]"
    assert "Parse: started for 1 selected paper" in err


def test_prepare_import_and_read_only_batch_status_offline(tmp_path, capsys):
    pdf_file = tmp_path / "source.pdf"
    pdf = PdfWriter()
    pdf.add_blank_page(width=100, height=100)
    pdf.write(pdf_file)
    common = ["--root", str(tmp_path), "--batch", "sample"]
    assert (
        main(
            [
                "prepare",
                "init",
                *common,
                "--from",
                "2024-01-01",
                "--to",
                "2024-01-31",
                "--term",
                "hypervelocity",
                "--term",
                "runaway",
                "--category",
                "astro-ph.GA",
                "--round",
                "2",
            ]
        )
        == 0
    )
    init = json.loads(capsys.readouterr().out)
    assert init["scope"]["terms"] == ["hypervelocity", "runaway"]
    assert (
        main(
            [
                "prepare",
                "import",
                "--root",
                str(tmp_path),
                "--file",
                str(pdf_file),
                "--id",
                PAPER,
                "--version",
                "2",
                "--title",
                "Synthetic paper",
                "--author",
                "Example",
                "--author",
                "Collaborator",
                "--provenance",
                "Offline test PDF",
            ]
        )
        == 0
    )
    imported = json.loads(capsys.readouterr().out)
    assert (imported["arxiv_id"], imported["arxiv_version"], imported["authors"]) == (
        PAPER,
        "v2",
        ["Example", "Collaborator"],
    )

    with prepare.PrepareWorkspace(tmp_path).write_lock():
        assert main(["prepare", "status", *common]) == 0
        status = json.loads(capsys.readouterr().out)
        assert not status["discovery_complete"] and "reports" not in status
        assert (
            main(["prepare", "status", *common, "--output", str(tmp_path / "report")])
            == 1
        )
        assert capsys.readouterr().err.startswith("Error: ")

    assert (
        main(["prepare", "status", *common, "--output", str(tmp_path / "report")]) == 0
    )
    exported = json.loads(capsys.readouterr().out)["reports"]
    assert exported == {
        "manifest": str(tmp_path / "report" / "manifest.json"),
        "list": str(tmp_path / "report" / "list.csv"),
    }
    assert (tmp_path / "report" / "list.csv").is_file()


@pytest.mark.parametrize(
    ("error", "code"), [("PrepareConflictError", 3), ("ArxivConnectionError", 1)]
)
def test_selected_download_issue_affects_exit_and_is_redacted_in_exports(
    tmp_path, monkeypatch, capsys, error, code
):
    ws = create_autospec(prepare.PrepareWorkspace, instance=True)
    monkeypatch.setattr(prepare, "PrepareWorkspace", lambda root: ws)
    manifest = batch()
    manifest["papers"][0]["issue"] = {
        "stage": "download",
        "message": f"{error}: failed with Bearer synthetic-secret-marker\nsecond line",
    }
    ws.get_manifest.return_value = manifest
    ws.download_batch.return_value = manifest
    ws.export_reports.side_effect = lambda batch_id, *, output_dir: write_reports(
        manifest, output_dir
    )
    output = tmp_path / "reports"
    assert (
        main(
            [
                "prepare",
                "download",
                "--root",
                str(tmp_path),
                "--batch",
                "sample",
                "--id",
                PAPER,
                "--output",
                str(output),
            ]
        )
        == code
    )
    out, err = capsys.readouterr()
    issue_out = json.loads(out)["papers"][0]["issue"]
    assert issue_out["stage"] == "download"
    assert issue_out["message"] == f"{error}: failed with Bearer [REDACTED]"
    assert "synthetic-secret-marker" not in out + err
    assert "second line" not in out + err
    assert "synthetic-secret-marker" not in (output / "manifest.json").read_text()
    with (output / "list.csv").open(newline="") as stream:
        issue = next(csv.DictReader(stream))["issue"]
    assert json.loads(issue)["stage"] == "download"
    assert json.loads(issue)["message"] == f"{error}: failed with Bearer [REDACTED]"
    assert "synthetic-secret-marker" not in issue


def test_direct_parse_rejects_versions_without_parsing(tmp_path, monkeypatch, capsys):
    ws = create_autospec(prepare.PrepareWorkspace, instance=True)
    monkeypatch.setattr(prepare, "PrepareWorkspace", lambda root: ws)
    assert (
        main(["prepare", "parse", "--root", str(tmp_path), "--id", PAPER + "v2"]) == 1
    )
    ws.parse_papers.assert_not_called()
    assert capsys.readouterr().err.startswith("Error: ")


@pytest.mark.parametrize(
    ("status", "diagnostic"),
    [
        (401, "MinerU authentication failed."),
        (403, "MinerU authentication failed."),
        (None, "A MinerU request failed."),
    ],
)
def test_mineru_service_failure_is_not_resumable_and_logs_live_progress(
    tmp_path, monkeypatch, capsys, status, diagnostic
):
    pdf_file = tmp_path / "source.pdf"
    pdf = PdfWriter()
    pdf.add_blank_page(width=100, height=100)
    pdf.write(pdf_file)
    assert (
        main(
            [
                "prepare",
                "import",
                "--root",
                str(tmp_path),
                "--file",
                str(pdf_file),
                "--id",
                PAPER + "v1",
                "--title",
                "Synthetic paper",
                "--author",
                "Example",
                "--provenance",
                "Synthetic local PDF",
            ]
        )
        == 0
    )
    capsys.readouterr()
    secret = "synthetic-mineru-key"
    monkeypatch.setenv("MINERU_TOKEN", secret)

    class FailingHttp:
        def request(self, method, url, **kwargs):
            out, err = capsys.readouterr()
            assert not out and secret not in err
            assert "Parse: MinerU POST request" in err
            assert kwargs["headers"] == {"Authorization": f"Bearer {secret}"}
            if status is None:
                raise prepare.MinerUError(f"Fake network failure with {secret}")
            return prepare.MinerUHttpResponse(status, secret.encode())

    monkeypatch.setattr(prepare, "RequestsMinerUHttp", FailingHttp)
    assert main(["prepare", "parse", "--root", str(tmp_path), "--id", PAPER]) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)["papers"][0]["state"] == "failed"
    assert err.splitlines()[-1] == f"Error: {diagnostic}"
    assert secret not in out + err
