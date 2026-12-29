# HVS-Catalog

An open catalog of published hypervelocity star (HVS) candidates, extracted from arXiv literature with a PDF evidence location for every measurement and text excerpts where available.

- **Website**: https://zhang2023-byte.github.io/hvs-catalog/
- **Current release**: software `1.0.0`, catalog data `2026-12-01` ([Zenodo DOI: `10.5281/zenodo.25747101`](https://doi.org/10.5281/zenodo.25747101); **841** stars, **8,264** value records from **161** contributing papers out of **415** reviewed; exact counts in [catalog/manifest.json](catalog/manifest.json))
- **Known issues**: tracked under [`data-defect`](https://github.com/zhang2023-byte/hvs-catalog/issues?q=is%3Aissue+label%3Adata-defect) issues — in `2026-12-01`, the `2003.12766v1` `ra`/`dec` standardized values for `HVS1` are out of range due to sexagesimal parsing ([Issue #6](https://github.com/zhang2023-byte/hvs-catalog/issues/6); use the archived SIMBAD coordinates instead).

Every reported value is kept as published—including author-reported (`own`), re-quoted (`cited`), and definition-`mismatch` records for traceability (the web summary tables display only `own` values and do not select a scientific "best" value). Check the original paper before using a value in scientific analysis.

## Quick start (Python)

Clone the repository or download `catalog.zip` from the website. Reading the catalog requires only the Python standard library:

```python
import json
from pathlib import Path

root = Path("catalog")  # Repository catalog/ or extracted catalog.zip
manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
index = json.loads((root / manifest["stars"]["path"]).read_text(encoding="utf-8"))

# Look up one star (e.g. S5-HVS1) and print all reported Galactic rest-frame speeds
entry = next(s for s in index["stars"] if s["display_name"] == "S5-HVS1")
star = json.loads((root / entry["file"]["path"]).read_text(encoding="utf-8"))

for q in star["quantities"]:
    if q["quantity"] == "galactic_rest_frame_velocity":
        for v in q["values"]:
            print(
                v["source"],
                v["attribution"],
                v["value"],
                v["unit"],
                "|",
                v.get("condition", ""),
            )
```

## Data format

Each star is stored as one JSON file under `catalog/stars/<slug>.json`. Top-level fields:

| Field | Description |
| --- | --- |
| `display_name`, `aliases`, `identifiers` | Primary display name, alternative names, and catalog IDs (including Gaia source IDs). |
| `sources` | Contributing papers keyed by versioned arXiv ID (title, authors, fixed PDF URL). |
| `contribution_types` | Whether each paper identifies the star as a candidate (`candidates_found`) or studies a prior candidate (`follow_up`), with supporting quotes. |
| `quantities` | Reported measurements grouped by quantity name. Each value keeps the original `value`, `unit`, `condition`, `source`, `attribution` (`own`, `cited`, or `mismatch`), `evidence` (PDF location and, where available, text excerpt), and optional `standard` (standardized unit) or `correction`. |
| `simbad` | Archived SIMBAD match (identifiers, coordinates, object type, spectral type, photometry) when available. |

Tracked quantities: `ra`, `dec` (deg), `distance` (kpc), `parallax` (mas), `proper_motion_ra`, `proper_motion_dec` (mas/yr), `radial_velocity` (km/s), `galactocentric_radius` (kpc), `galactic_rest_frame_velocity` (km/s), `bound_probability`, `unbound_probability` (0–1).

## Running locally & documentation

The extraction, catalog-build, and static-site tools require Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/):

```bash
uv sync --frozen --python 3.12
uv run hvs-catalog --help
```

- [Pipeline](docs/pipeline.md): paper preparation, extraction, catalog build, and scoring commands.
- [Maintenance](docs/maintenance.md): data release workflow, website build, and verification rules.
- [Science rules](docs/science-rules.md): extraction criteria and quantity definitions.
- [Architecture decisions](docs/adr) and [Glossary](GLOSSARY.md): design notes and terminology.

## Citation

If you use measurements found through HVS-Catalog, **please cite the original papers** recorded with each value (the website's Papers page provides BibTeX for all contributing papers).

If you use the compiled catalog or software, please cite the release version you used (see [CITATION.cff](CITATION.cff)):

```bibtex
@dataset{zhang2026hvscatalog,
  author    = {Zhang, Jian and Du, Cuihua and Deng, Shunhong},
  title     = {{HVS-Catalog: An AI-assisted open catalog of hypervelocity stars}},
  year      = {2026},
  version   = {1.0.0 (data version 2026-12-01)},
  publisher = {Zenodo},
  doi       = {10.5281/zenodo.25747101},
  url       = {https://doi.org/10.5281/zenodo.25747101}
}
```

## License and credits

- **Software**: [MIT License](LICENSE).
- **Compiled catalog data (`catalog/`)**: [CC BY 4.0](LICENSE-DATA). This covers the catalog compilation; credit for individual measurements belongs to the authors of the original papers.
- **Third-party services**: archived metadata from SIMBAD (CDS, Strasbourg, France), preprints from arXiv, and offline finding charts from CDS HiPS2FITS (Pan-STARRS DR1, SkyMapper DR4, and DSS2).
