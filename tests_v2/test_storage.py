"""Black-box behavioral tests for hvs_v2.storage."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from _arch import assert_allowed_imports

from hvs_v2.science import (
    ArtifactRef,
    AuditMetadata,
    EvidenceAudit,
    dump_contribution,
    load_rules,
    parse_contribution,
)
from hvs_v2.storage import (
    FinalRun,
    PdfProvenance,
    PreparedBlock,
    PreparedDocument,
    PreparedImage,
    PreparedMetadata,
    RosterDiagnostics,
    StarDiagnostics,
    StorageError,
    final_result_dir,
    prepared_paper_dir,
    read_final_result,
    read_prepared_paper,
    write_final_result,
    write_prepared_paper,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_CONTRIBUTION_FIXTURE = (
    REPO_ROOT / "tests" / "fixtures" / "literature_contribution.json"
)

SAMPLE_PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
SAMPLE_PNG = b"\x89PNG\r\n\x1a\nfake-png-bytes"
SAMPLE_ZIP = b"PK\x05\x06" + b"\x00" * 18


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sample_prepared(
    arxiv_id: str = "2401.12345",
    *,
    with_image: bool = True,
) -> tuple[PreparedMetadata, PreparedDocument, dict[str, bytes]]:
    pdf_hash = _sha256(SAMPLE_PDF)
    img_hash = _sha256(SAMPLE_PNG)
    metadata = PreparedMetadata(
        arxiv_id=arxiv_id,
        arxiv_version="v1",
        title="A sample hypervelocity star paper",
        authors=["A. Researcher", "B. Astronomer"],
        pdf_sha256=pdf_hash,
        origin={"kind": "arxiv", "url": f"https://arxiv.org/pdf/{arxiv_id}v1"},
    )
    images_meta = (
        [
            PreparedImage(
                path="images/p1-b1-0.png",
                sha256=img_hash,
                media_type="image/png",
            )
        ]
        if with_image
        else []
    )
    document = PreparedDocument(
        arxiv_id=arxiv_id,
        arxiv_version="v1",
        pdf_sha256=pdf_hash,
        blocks=[
            PreparedBlock(
                page=1,
                block_id="p1-b0",
                block_type="text",
                text="HVS1 has a radial velocity of 700 km/s.",
            ),
            PreparedBlock(
                page=1,
                block_id="p1-b1",
                block_type="table",
                text="Table 1: Measurements.",
                images=images_meta,
            ),
        ],
    )
    image_bytes = {"images/p1-b1-0.png": SAMPLE_PNG} if with_image else {}
    return metadata, document, image_bytes


def test_prepared_paper_round_trip_with_images_and_mineru_zip(tmp_path: Path):
    meta, doc, images = _sample_prepared("astro-ph/0501234", with_image=True)
    folder = prepared_paper_dir(tmp_path / "prepared", meta.arxiv_id)
    assert folder.name == "astro-ph_0501234"

    write_prepared_paper(
        folder,
        pdf_bytes=SAMPLE_PDF,
        metadata=meta,
        document=doc,
        images=images,
        mineru_zip=SAMPLE_ZIP,
    )
    loaded = read_prepared_paper(folder)
    assert loaded.metadata == meta
    assert loaded.document == doc
    assert loaded.document.format_version == 1
    assert loaded.has_mineru_zip is True
    assert loaded.text_blocks() == {
        "T:p1-b0": "HVS1 has a radial velocity of 700 km/s.",
        "T:p1-b1": "Table 1: Measurements.",
    }
    assert loaded.read_image(loaded.document.blocks[1].images[0]) == SAMPLE_PNG


def test_prepared_paper_round_trip_text_only_without_mineru_zip(tmp_path: Path):
    meta, doc, images = _sample_prepared("2401.12345", with_image=False)
    doc = doc.model_copy(
        update={
            "parser": {"name": "mineru-v4", "model_version": "vlm"},
            "preparation_issues": ["No readable content was returned for PDF page 2."],
        }
    )
    folder = prepared_paper_dir(tmp_path / "prepared", meta.arxiv_id)
    write_prepared_paper(
        folder,
        pdf_bytes=SAMPLE_PDF,
        metadata=meta,
        document=doc,
        images=images,
    )
    loaded = read_prepared_paper(folder)
    assert loaded.has_mineru_zip is False
    assert loaded.document.parser == {"name": "mineru-v4", "model_version": "vlm"}
    assert loaded.document.preparation_issues == [
        "No readable content was returned for PDF page 2."
    ]
    assert not (folder / "mineru.zip").exists()
    assert not (folder / "images").exists()


def test_prepared_paper_refuses_overwrite_and_leaves_no_staging_on_error(
    tmp_path: Path,
):
    meta, doc, images = _sample_prepared()
    folder = prepared_paper_dir(tmp_path / "prepared", meta.arxiv_id)
    write_prepared_paper(
        folder, pdf_bytes=SAMPLE_PDF, metadata=meta, document=doc, images=images
    )
    with pytest.raises(StorageError):
        write_prepared_paper(
            folder, pdf_bytes=SAMPLE_PDF, metadata=meta, document=doc, images=images
        )

    bad_folder = prepared_paper_dir(tmp_path / "prepared", "2401.99999")
    with pytest.raises(StorageError):
        write_prepared_paper(
            bad_folder,
            pdf_bytes=b"tampered pdf",
            metadata=meta,
            document=doc,
            images=images,
        )
    assert not bad_folder.exists()
    assert not list((tmp_path / "prepared").glob("*.staging"))


def test_prepared_paper_rejects_tampered_pdf_images_version_and_empty_shell(
    tmp_path: Path,
):
    meta, doc, images = _sample_prepared()

    # Empty shell (no text, no images)
    empty_doc = PreparedDocument(
        arxiv_id=meta.arxiv_id,
        arxiv_version=meta.arxiv_version,
        pdf_sha256=meta.pdf_sha256,
        blocks=[PreparedBlock(page=1, block_id="p1-b0", block_type="text", text="")],
    )
    with pytest.raises(StorageError):
        write_prepared_paper(
            tmp_path / "empty",
            pdf_bytes=SAMPLE_PDF,
            metadata=meta,
            document=empty_doc,
            images={},
        )

    # Path escape on image
    escaped_doc = doc.model_copy(
        update={
            "blocks": [
                PreparedBlock(
                    page=1,
                    block_id="p1-b0",
                    block_type="table",
                    text="T",
                    images=[
                        PreparedImage(
                            path="images/../escape.png",
                            sha256=_sha256(SAMPLE_PNG),
                            media_type="image/png",
                        )
                    ],
                )
            ]
        }
    )
    with pytest.raises(StorageError):
        write_prepared_paper(
            tmp_path / "escape",
            pdf_bytes=SAMPLE_PDF,
            metadata=meta,
            document=escaped_doc,
            images={"images/../escape.png": SAMPLE_PNG},
        )

    # Tampered PDF on disk
    f_pdf = tmp_path / "tamper_pdf"
    write_prepared_paper(
        f_pdf, pdf_bytes=SAMPLE_PDF, metadata=meta, document=doc, images=images
    )
    (f_pdf / "paper.pdf").write_bytes(b"replaced pdf")
    with pytest.raises(StorageError):
        read_prepared_paper(f_pdf)

    # Tampered image on disk
    f_img = tmp_path / "tamper_img"
    write_prepared_paper(
        f_img, pdf_bytes=SAMPLE_PDF, metadata=meta, document=doc, images=images
    )
    (f_img / "images" / "p1-b1-0.png").write_bytes(b"corrupted png")
    with pytest.raises(StorageError):
        read_prepared_paper(f_img)

    # Missing image on disk
    f_missing = tmp_path / "missing_img"
    write_prepared_paper(
        f_missing, pdf_bytes=SAMPLE_PDF, metadata=meta, document=doc, images=images
    )
    (f_missing / "images" / "p1-b1-0.png").unlink()
    with pytest.raises(StorageError):
        read_prepared_paper(f_missing)

    # Unsupported format_version
    f_ver = tmp_path / "bad_ver"
    write_prepared_paper(
        f_ver, pdf_bytes=SAMPLE_PDF, metadata=meta, document=doc, images=images
    )
    raw = json.loads((f_ver / "prepared.json").read_text(encoding="utf-8"))
    raw["format_version"] = 2
    (f_ver / "prepared.json").write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(StorageError):
        read_prepared_paper(f_ver)

    # Symlink rejection
    f_real = tmp_path / "real_folder"
    write_prepared_paper(
        f_real, pdf_bytes=SAMPLE_PDF, metadata=meta, document=doc, images=images
    )
    f_link = tmp_path / "symlink_folder"
    f_link.symlink_to(f_real)
    with pytest.raises(StorageError):
        read_prepared_paper(f_link)

    # Wrong entry types (directory where file expected, file where directory expected)
    f_mineru_dir = tmp_path / "mineru_as_dir"
    write_prepared_paper(
        f_mineru_dir, pdf_bytes=SAMPLE_PDF, metadata=meta, document=doc, images=images
    )
    (f_mineru_dir / "mineru.zip").mkdir()
    with pytest.raises(StorageError):
        read_prepared_paper(f_mineru_dir)

    meta_noimg, doc_noimg, _ = _sample_prepared(with_image=False)
    f_img_file = tmp_path / "images_as_file"
    write_prepared_paper(
        f_img_file,
        pdf_bytes=SAMPLE_PDF,
        metadata=meta_noimg,
        document=doc_noimg,
        images={},
    )
    (f_img_file / "images").write_text("not a dir", encoding="utf-8")
    with pytest.raises(StorageError):
        read_prepared_paper(f_img_file)

    f_meta_dir = tmp_path / "meta_as_dir"
    write_prepared_paper(
        f_meta_dir, pdf_bytes=SAMPLE_PDF, metadata=meta, document=doc, images=images
    )
    (f_meta_dir / "metadata.json").unlink()
    (f_meta_dir / "metadata.json").mkdir()
    with pytest.raises(StorageError):
        read_prepared_paper(f_meta_dir)


def _sample_delivery_parts():
    raw = json.loads(SAMPLE_CONTRIBUTION_FIXTURE.read_text(encoding="utf-8"))
    contribution = parse_contribution(raw)
    science_bytes = dump_contribution(contribution).encode("utf-8")
    audit = EvidenceAudit(
        metadata=AuditMetadata(
            arxiv_id=contribution.metadata.arxiv_id,
            arxiv_version=contribution.metadata.version,
            result_ref=ArtifactRef(
                path="literature_contribution.json",
                sha256=_sha256(science_bytes),
            ),
        ),
        quote_mismatches=[],
    )
    rules_ref = load_rules().fingerprint
    pdf = PdfProvenance(
        sha256=_sha256(SAMPLE_PDF),
        origin={
            "kind": "arxiv",
            "arxiv_id": f"{contribution.metadata.arxiv_id}{contribution.metadata.version}",
        },
    )
    roster = RosterDiagnostics(status="complete", issues=[], rejected={})
    stars = [
        StarDiagnostics(
            roster_index=0,
            result_index=0,
            status="complete",
            issues=[],
            rejected={},
        )
    ]
    return contribution, audit, rules_ref, pdf, roster, stars


@pytest.mark.parametrize("completion", ["complete", "partial"])
def test_final_result_complete_and_partial_round_trip(tmp_path: Path, completion):
    contribution, audit, rules_ref, pdf, roster, stars = _sample_delivery_parts()
    if completion == "partial":
        roster = RosterDiagnostics(
            status="partial",
            issues=[{"code": "dropped_invalid_star", "roster_index": 1}],
            rejected={"stars": [{"roster_index": 1, "reason": "missing_location"}]},
        )
        stars = [
            StarDiagnostics(
                roster_index=0,
                result_index=0,
                status="complete",
                issues=[],
                rejected={},
            ),
            StarDiagnostics(
                roster_index=2,
                result_index=1,
                status="partial",
                issues=[{"code": "dropped_invalid_value"}],
                rejected={"values": [{"quantity": "parallax", "reason": "null_unit"}]},
            ),
        ]
    folder = final_result_dir(tmp_path / "results", contribution.metadata.arxiv_id)

    written = write_final_result(
        folder,
        arxiv_id=contribution.metadata.arxiv_id,
        arxiv_version=contribution.metadata.version,
        completion=completion,
        software_version="1.0.0",
        rules=rules_ref,
        pdf=pdf,
        roster=roster,
        stars=stars,
        contribution=contribution,
        audit=audit,
    )
    assert isinstance(written.run, FinalRun)
    assert written.run.format_version == 1
    assert {p.name for p in folder.iterdir()} == {
        "run.json",
        "literature_contribution.json",
        "evidence_audit.json",
    }

    loaded_eval = read_final_result(folder, allow_failed=True)
    loaded_catalog = read_final_result(folder, allow_failed=False)
    assert loaded_eval == loaded_catalog
    assert loaded_eval.contribution == contribution
    assert loaded_eval.audit == audit
    assert loaded_eval.run.rules == rules_ref
    assert loaded_eval.run.software_version == "1.0.0"
    if completion == "partial":
        assert [(s.roster_index, s.result_index) for s in loaded_eval.run.stars] == [
            (0, 0),
            (2, 1),
        ]


def test_final_result_failed_round_trip_and_catalog_rejection(tmp_path: Path):
    _, _, rules_ref, pdf, _, _ = _sample_delivery_parts()
    folder = final_result_dir(tmp_path / "results", "astro-ph/0501234")
    assert folder.name == "astro-ph_0501234"

    write_final_result(
        folder,
        arxiv_id="astro-ph/0501234",
        arxiv_version="v1",
        completion="failed",
        software_version="1.0.0",
        rules=rules_ref,
        pdf=pdf,
        roster=RosterDiagnostics(
            status="failed",
            issues=[{"code": "model_timeout"}],
            rejected={},
        ),
        stars=[],
        error="Roster extraction timed out after 3 attempts.",
    )
    assert {p.name for p in folder.iterdir()} == {"run.json"}

    loaded = read_final_result(folder, allow_failed=True)
    assert loaded.run.completion == "failed"
    assert loaded.run.error == "Roster extraction timed out after 3 attempts."
    assert loaded.contribution is None
    assert loaded.audit is None

    with pytest.raises(StorageError, match="failed"):
        read_final_result(folder, allow_failed=False)


def test_final_result_rejects_invalid_writes_overwrites_and_tampering(tmp_path: Path):
    contribution, audit, rules_ref, pdf, roster, stars = _sample_delivery_parts()

    # Complete without contribution/audit -> rejected, no staging left behind
    with pytest.raises(StorageError):
        write_final_result(
            tmp_path / "bad_complete",
            arxiv_id=contribution.metadata.arxiv_id,
            arxiv_version=contribution.metadata.version,
            completion="complete",
            software_version="1.0.0",
            rules=rules_ref,
            pdf=pdf,
            roster=roster,
            stars=stars,
        )
    assert not (tmp_path / "bad_complete").exists()

    # Failed without error or with contribution -> rejected
    with pytest.raises(StorageError):
        write_final_result(
            tmp_path / "bad_failed_no_err",
            arxiv_id="2401.12345",
            arxiv_version="v1",
            completion="failed",
            software_version="1.0.0",
            rules=rules_ref,
            pdf=pdf,
            roster=RosterDiagnostics(status="failed", issues=[], rejected={}),
            stars=[],
        )
    with pytest.raises(StorageError):
        write_final_result(
            tmp_path / "bad_failed_with_doc",
            arxiv_id=contribution.metadata.arxiv_id,
            arxiv_version=contribution.metadata.version,
            completion="failed",
            software_version="1.0.0",
            rules=rules_ref,
            pdf=pdf,
            roster=RosterDiagnostics(status="failed", issues=[], rejected={}),
            stars=[],
            contribution=contribution,
            audit=audit,
            error="boom",
        )

    # Cross-file mismatch on write (wrong arxiv_id)
    with pytest.raises(StorageError):
        write_final_result(
            tmp_path / "bad_mismatch",
            arxiv_id="2401.99999",
            arxiv_version=contribution.metadata.version,
            completion="complete",
            software_version="1.0.0",
            rules=rules_ref,
            pdf=pdf,
            roster=roster,
            stars=stars,
            contribution=contribution,
            audit=audit,
        )

    # Write one valid complete result and test tamper/overwrite checks
    good = tmp_path / "good"
    write_final_result(
        good,
        arxiv_id=contribution.metadata.arxiv_id,
        arxiv_version=contribution.metadata.version,
        completion="complete",
        software_version="1.0.0",
        rules=rules_ref,
        pdf=pdf,
        roster=roster,
        stars=stars,
        contribution=contribution,
        audit=audit,
    )
    # Refuse overwrite
    with pytest.raises(StorageError):
        write_final_result(
            good,
            arxiv_id=contribution.metadata.arxiv_id,
            arxiv_version=contribution.metadata.version,
            completion="complete",
            software_version="1.0.0",
            rules=rules_ref,
            pdf=pdf,
            roster=roster,
            stars=stars,
            contribution=contribution,
            audit=audit,
        )

    # Extra stray file in complete dir
    (good / "stray.txt").write_text("noise", encoding="utf-8")
    with pytest.raises(StorageError):
        read_final_result(good)
    (good / "stray.txt").unlink()

    # Byte tamper in literature_contribution.json
    orig_science = (good / "literature_contribution.json").read_bytes()
    (good / "literature_contribution.json").write_bytes(orig_science + b" ")
    with pytest.raises(StorageError):
        read_final_result(good)
    (good / "literature_contribution.json").write_bytes(orig_science)

    # Unsupported format_version in run.json
    orig_run = (good / "run.json").read_bytes()
    run_obj = json.loads(orig_run)
    run_obj["format_version"] = 2
    (good / "run.json").write_text(json.dumps(run_obj), encoding="utf-8")
    with pytest.raises(StorageError):
        read_final_result(good)
    (good / "run.json").write_bytes(orig_run)

    # Explicit null for disallowed fields in run.json is rejected on read
    run_null_err = json.loads(orig_run)
    run_null_err["error"] = None
    (good / "run.json").write_text(json.dumps(run_null_err), encoding="utf-8")
    with pytest.raises(StorageError):
        read_final_result(good)
    (good / "run.json").write_bytes(orig_run)

    # Directory named run.json raises StorageError (not IsADirectoryError)
    run_is_dir = tmp_path / "run_as_dir"
    run_is_dir.mkdir()
    (run_is_dir / "run.json").mkdir()
    with pytest.raises(StorageError):
        read_final_result(run_is_dir)

    # Symlink rejection
    link = tmp_path / "good_link"
    link.symlink_to(good)
    with pytest.raises(StorageError):
        read_final_result(link)

    # Extra file and explicit null result_ref in failed dir
    failed_dir = tmp_path / "failed_extra"
    write_final_result(
        failed_dir,
        arxiv_id="2401.12345",
        arxiv_version="v1",
        completion="failed",
        software_version="1.0.0",
        rules=rules_ref,
        pdf=pdf,
        roster=RosterDiagnostics(status="failed", issues=[], rejected={}),
        stars=[],
        error="failed cleanly",
    )
    orig_failed_run = (failed_dir / "run.json").read_bytes()
    failed_null = json.loads(orig_failed_run)
    failed_null["result_ref"] = None
    (failed_dir / "run.json").write_text(json.dumps(failed_null), encoding="utf-8")
    with pytest.raises(StorageError):
        read_final_result(failed_dir)
    (failed_dir / "run.json").write_bytes(orig_failed_run)

    (failed_dir / "literature_contribution.json").write_text("{}", encoding="utf-8")
    with pytest.raises(StorageError):
        read_final_result(failed_dir)


def test_storage_module_depends_only_on_science():
    assert_allowed_imports(
        REPO_ROOT / "src" / "hvs_v2" / "storage",
        allowed_hvs_v2_modules=frozenset({"science"}),
    )
