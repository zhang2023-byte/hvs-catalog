"""Concise About page content derived from the catalog summary."""

from urllib.parse import urlencode

SEARCH_TERMS = (
    "hypervelocity star",
    "hyper-velocity star",
    "high velocity star",
    "unbound star",
)
SEARCH_PERIOD = ("January 2005", "November 2026")


def about_view(index, search_terms, search_period, simbad_date):
    repository = index["repository"].rstrip("/")
    terms = [f"“{term}”" for term in search_terms]
    if not terms:
        raise ValueError("Search terms must include at least one term")
    terms = ", ".join(terms[:-1]) + " or " + terms[-1] if len(terms) > 1 else terms[0]
    start, end = search_period
    simbad = (
        f"Latest SIMBAD query: {simbad_date}."
        if simbad_date
        else "No SIMBAD queries were recorded."
    )
    return {
        "title": "About HVS Catalog",
        "sections": [
            {
                "title": "About",
                "paragraphs": [
                    (
                        "HVS Catalog compiles published measurements of hypervelocity "
                        "star candidates from the literature. Being listed does not "
                        "mean a star is genuinely unbound; later studies that find a "
                        "candidate bound are kept alongside the original claim."
                    ),
                    (
                        f"Data version {index['data_version']} contains "
                        f"{index['star_count']} stars from "
                        f"{index['contributing_papers']} contributing papers (out of "
                        f"{index['paper_count']} arXiv papers searched for {terms}, "
                        f"submitted {start} to {end}). Records are extracted from fixed "
                        "PDFs with an AI-assisted workflow and human review, matched "
                        "across papers by shared identifiers, SIMBAD, or coordinates "
                        f"(≤ 1″ automatic, 1″–5″ reviewed). {simbad} The catalog is not "
                        "guaranteed to be complete; check the original paper before "
                        "relying on any measurement."
                    ),
                ],
            },
            {
                "title": "Reading the tables",
                "paragraphs": [
                    (
                        "Summary values on the homepage and at the top of each star "
                        "page follow a fixed display rule (most recent paper's own "
                        "measurement, preferring values with uncertainties) for quick "
                        "browsing—they are not scientific best estimates. Click any "
                        "value to inspect its reporting condition, PDF evidence "
                        "location (and text excerpt where available), and fixed PDF "
                        "link."
                    ),
                    (
                        "Units: v_GRF and RV in km/s; d and r_GC in kpc; parallax in "
                        "mas; proper motions μα* and μδ in mas/yr; probabilities on "
                        "0–1. Years come from arXiv identifiers. Star pages also show "
                        "an archived SIMBAD summary and, when coordinates are "
                        "available, a 2′ × 2′ offline survey finding chart."
                    ),
                ],
            },
            {
                "title": "Downloads",
                "paragraphs": [
                    (
                        "Download catalog.zip for the full catalog: one JSON file per "
                        "star containing every reported measurement, condition, and "
                        "supporting PDF evidence, with no selected default values. Individual "
                        "JSON files are also linked from each star page. See the "
                        "GitHub README for the JSON schema and a Python reading "
                        "example."
                    ),
                ],
                "links": [
                    {
                        "label": "catalog.zip",
                        "url": "downloads/catalog.zip",
                        "download": True,
                    },
                    {
                        "label": "Format & Python example (GitHub)",
                        "url": repository + "#quick-start-python",
                    },
                ],
            },
            {
                "title": "Citation, license and corrections",
                "paragraphs": [
                    (
                        "Cite the original papers for any measurements you use (the "
                        "Papers page provides BibTeX for all contributing papers). If "
                        "you use the compiled catalog, cite data_version "
                        f"{index['data_version']} using the repository metadata in "
                        "CITATION.cff."
                    ),
                    (
                        "The catalog compilation is licensed under CC BY 4.0 and the "
                        "software under the MIT License; credit for each measurement "
                        "belongs to the authors of the original papers. Archived "
                        "metadata come from SIMBAD (CDS, Strasbourg, France), "
                        "preprints from arXiv, and offline finding charts from CDS "
                        "HiPS2FITS (Pan-STARRS DR1, SkyMapper DR4, and DSS2)."
                    ),
                ],
                "links": [
                    {
                        "label": "Known issues",
                        "url": repository
                        + "/issues?"
                        + urlencode({"q": "is:issue label:data-defect"}),
                    },
                    {"label": "Report an error", "url": repository + "/issues/new"},
                ],
            },
        ],
    }
