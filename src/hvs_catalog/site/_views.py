"""Derive scientific display decisions once, before browser rendering."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from html import unescape
from urllib.parse import urlencode

from hvs_catalog.science import normalize_catalog_identifier

BAND_ORDER = ("U", "u", "B", "g", "V", "G", "r", "R", "i", "I", "z", "J", "H", "K")
BAND_ORDER_INDEX = {band: i for i, band in enumerate(BAND_ORDER)}

UNCLASSIFIED = "Unclassified"
SPECTRAL_CLASS_ORDER = (
    "O",
    "B",
    "A",
    "F",
    "G",
    "K",
    "M",
    "Subdwarf (sd)",
    "White dwarf (D)",
    "Carbon / CEMP",
    "Other",
)

# Order, public label, standard unit, and machine-readable CSV column stem.
QUANTITIES = (
    ("galactic_rest_frame_velocity", "v_GRF", "km/s", "v_grf_km_s"),
    ("distance", "d", "kpc", "d_kpc"),
    ("galactocentric_radius", "r_GC", "kpc", "r_gc_kpc"),
    ("radial_velocity", "RV", "km/s", "rv_km_s"),
    ("unbound_probability", "P_unbound", "", "p_unbound"),
    ("bound_probability", "P_bound", "", "p_bound"),
    ("parallax", "Parallax", "mas", "parallax_mas"),
    ("proper_motion_ra", "μα*", "mas/yr", "pm_ra_mas_yr"),
    ("proper_motion_dec", "μδ", "mas/yr", "pm_dec_mas_yr"),
)
HOME_KEYS = [QUANTITIES[i][0] for i in (0, 1, 3, 4, 5)]
NUMERIC_FIELDS = (
    "value",
    "error",
    "lower_error",
    "upper_error",
    "lower_bound",
    "upper_bound",
)


def arxiv_order(source):
    """Order by submission month and sequence, never by revision/publication date."""
    bare = re.sub(r"v\d+$", "", source).rsplit("/", 1)[-1]
    match = re.fullmatch(r"(\d{2})(\d{2})\.?([0-9]+)", bare)
    if not match:
        raise ValueError(f"Invalid arXiv identifier: {source}")
    year, month, number = map(int, match.groups())
    return (1900 + year if year >= 91 else 2000 + year, month, number)


def source_view(key, source):
    author = source["authors"][0] if source.get("authors") else "Unknown author"
    # arXiv metadata supplies full names; retain common surname particles.
    parts = author.split()
    surname = author.split(",", 1)[0] if "," in author else parts[-1]
    if "," not in author:
        i = len(parts) - 2
        while i >= 0 and parts[i].lower() in {
            "de",
            "del",
            "der",
            "van",
            "von",
            "da",
            "di",
            "la",
        }:
            surname = parts[i] + " " + surname
            i -= 1
    short = surname + (" et al." if len(source.get("authors", [])) > 1 else "")
    year = arxiv_order(key)[0]
    return {
        "id": key,
        "year": year,
        "short": short,
        "label": f"{short} {year}",
        "title": source["title"],
        "url": "https://arxiv.org/abs/" + key,
    }


def tier(value):
    standard = value.get("standard")
    if value.get("attribution") != "own" or not standard:
        return -1
    if "value" in standard:
        return (
            2
            if any(k in standard for k in ("error", "lower_error", "upper_error"))
            else 1
        )
    return 0 if any(k in standard for k in ("lower_bound", "upper_bound")) else -1


def choose(values):
    candidates = [v for v in values if tier(v) >= 0]
    # max keeps the first occurrence when the scientific priority ties.
    return max(
        candidates, key=lambda v: (tier(v), arxiv_order(v["source"])), default=None
    )


def equal_errors(upper, lower):
    try:
        a, b = Decimal(upper), Decimal(lower)
        return a.is_finite() and b.is_finite() and a == b
    except InvalidOperation:
        return False


def format_number(data):
    if "value" in data:
        result = str(data["value"])
        if "error" in data:
            result += f" ± {data['error']}"
        elif (
            "upper_error" in data
            and "lower_error" in data
            and equal_errors(data["upper_error"], data["lower_error"])
        ):
            error = min(
                (data["upper_error"], data["lower_error"]),
                key=lambda x: Decimal(x).as_tuple().exponent,
            )
            result += f" ± {error}"
        else:
            if "upper_error" in data:
                result += f" +{data['upper_error']}"
            if "lower_error" in data:
                result += f" −{data['lower_error']}"
    elif "lower_bound" in data and "upper_bound" in data:
        result = f"{data['lower_bound']}–{data['upper_bound']}"
    elif "lower_bound" in data:
        result = f"> {data['lower_bound']}"
    elif "upper_bound" in data:
        result = f"< {data['upper_bound']}"
    else:
        result = "—"
    return ("~" if data.get("approximate") else "") + result.replace("-", "−")


# Match HTML elements with attributes while preserving scientific text such as <v>.
_TAG = re.compile(
    r"<(/?)(a|abbr|address|area|article|aside|audio|b|base|bdi|bdo|blockquote|body|br|button|"
    r"canvas|caption|cite|code|col|colgroup|data|datalist|dd|del|details|dfn|dialog|div|"
    r"dl|dt|em|embed|fieldset|figcaption|figure|footer|form|h[1-6]|head|header|hgroup|hr|html|"
    r"i|iframe|img|input|ins|kbd|label|legend|li|link|main|map|mark|menu|meta|meter|nav|"
    r"noscript|object|ol|optgroup|option|output|p|picture|pre|progress|q|rp|rt|ruby|s|samp|"
    r"script|search|section|select|slot|small|source|span|strong|style|sub|summary|sup|table|"
    r"tbody|td|template|textarea|tfoot|th|thead|time|title|tr|track|u|ul|var|video|wbr)"
    r"""(?:\s+[\w:.-]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s<>'"=`]+))?)*\s*/?>""",
    re.IGNORECASE,
)


def clean_quote(text):
    parts = []
    start = 0
    for tag in _TAG.finditer(text):
        parts.append(unescape(text[start : tag.start()]))
        closing, name = tag[1], tag[2].lower()
        if name in {"tr", "br", "p"}:
            parts.append("\n")
        elif name in {"th", "td"} and closing:
            parts.append("\t")
        start = tag.end()
    parts.append(unescape(text[start:]))
    return "\n".join(
        " | ".join(cell.strip() for cell in line.strip().split("\t"))
        for line in "".join(parts).splitlines()
        if line.strip()
    )


def evidence_view(value, pdf_url):
    pages = {}

    def append(page, quote, label=""):
        if page not in pages:
            pages[page] = {
                "page": page,
                "url": f"{pdf_url}#page={page}",
                "quotes": [],
            }
        pages[page]["quotes"].append({"text": quote, "label": label})

    corrected = bool(value.get("correction"))
    for evidence in value.get("correction", {}).get("evidence", []):
        append(evidence["page"], clean_quote(evidence["quote"]), "PDF correction")
    for evidence in value.get("evidence", []):
        match = re.fullmatch(r"[TI]:p([1-9]\d*)-b\d+", evidence["location"])
        if not match:
            raise ValueError("Evidence has no physical PDF page")
        page = int(match[1])
        append(
            page,
            clean_quote(evidence["quote"])
            if evidence.get("quote")
            else "image evidence, no text quote",
            "Original extraction evidence" if corrected else "",
        )
    for page in pages.values():
        text_quotes = [
            quote
            for quote in page["quotes"]
            if quote["text"] and quote["text"] != "image evidence, no text quote"
        ]
        if text_quotes:
            page["quotes"] = text_quotes
    return list(pages.values())


def value_view(value, sources, own_count=1):
    source = source_view(value["source"], sources[value["source"]])
    data = value.get("standard", value)
    label = {"own": "", "cited": "quoted", "mismatch": "not comparable"}[
        value["attribution"]
    ]
    display = format_number(data)
    unit = data.get("unit", "")
    if unit == "1":
        unit = ""
    raw_unit = value.get("unit", "")
    if raw_unit == "1":
        raw_unit = ""
    raw = format_number(value) + (" " + raw_unit if raw_unit else "")
    displayed_value = display + (" " + unit if unit else "")
    pdf_url = sources[value["source"]]["pdf_url"]
    corrected = bool(value.get("correction"))
    return {
        "display": display,
        "table_display": display
        + (f" {unit}" if unit and not value.get("standard") else ""),
        "unit": unit,
        "raw": raw,
        "reported": ("PDF-corrected value: " if corrected else "Reported value: ") + raw
        if raw != displayed_value
        else "",
        "correction_notice": "Corrected against the fixed PDF." if corrected else "",
        "source": source,
        "tooltip": source["label"]
        + (f" · 1 of {own_count} values" if own_count > 1 else ""),
        "condition": value.get("condition", ""),
        "label": label,
        "evidence": evidence_view(value, pdf_url),
    }


def search_key(text):
    return re.sub(r"[\s−–-]+", "", text).lower()


def name_key(text):
    return re.sub(r"[\s−–-]+", "", text).casefold()


def aliases(star):
    """Rank names by source frequency under the shared name comparison."""
    groups = defaultdict(list)
    for identifier in star["identifiers"]:
        groups[name_key(identifier["value"])].append(identifier)
    names = []
    for identity, items in groups.items():
        if identity == name_key(star["display_name"]):
            continue
        spellings = defaultdict(set)
        for item in items:
            spellings[item["value"]].add(item["source"])
        spelling = min(spellings, key=lambda s: (-len(spellings[s]), len(s), s))
        names.append((-len({i["source"] for i in items}), spelling))
    result = [s for _, s in sorted(names)]
    seen = {name_key(s) for s in [star["display_name"], *result]}
    for name in star.get("aliases", []) + star.get("simbad", {}).get(
        "selected", {}
    ).get("aliases", []):
        if name_key(name) not in seen:
            result.append(name)
            seen.add(name_key(name))
    return result


def gaia_id(star, names):
    names = [
        star["display_name"],
        *[i["value"] for i in star["identifiers"]],
        *names,
    ]
    ids = []
    for name in names:
        for identifier in re.findall(
            r"Gaia\s*E?DR3\s*(\d+)", normalize_catalog_identifier(name), re.IGNORECASE
        ):
            if identifier not in ids:
                ids.append(identifier)
    if len(ids) > 1:
        raise ValueError(f"Conflicting Gaia DR3 identifiers for {star['display_name']}")
    return ids[0] if ids else ""


def visible_aliases(names, gaia):
    """Filter header aliases without removing any catalog search terms."""
    result = []
    for name in names:
        if gaia and re.search(rf"(?<!\d){re.escape(gaia)}(?!\d)", name):
            continue
        if re.search(r"\bet\s+al\.", name, re.IGNORECASE):
            continue
        if re.fullmatch(r"\s*HVS\s*", name, re.IGNORECASE):
            continue
        if re.fullmatch(
            r"\s*(?:\d+|#\s*\d+|(?:id|no\.?|number|star|object|source|candidate)"
            r"[\s:#._-]*(?:[A-Z]?\d+|[A-Z]))\s*",
            name,
            re.IGNORECASE,
        ):
            continue
        result.append(name)
    return result


def coordinate_prefix(name):
    """Recognize a catalog prefix followed by a compact signed coordinate pair."""
    match = re.fullmatch(
        r"\s*(.*?)\s*J?\s*\d+(?:\.\d+)?[+−–-]\d+(?:\.\d+)?\s*",
        name,
        re.IGNORECASE,
    )
    if not match:
        return None
    return re.sub(r"\s+", "", match[1]).casefold() or None


def header_aliases(names):
    """Fill three header slots without repeating a coordinate catalog prefix."""
    shown, more, prefixes = [], [], set()
    for name in names:
        prefix = coordinate_prefix(name)
        if len(shown) == 3 or (prefix is not None and prefix in prefixes):
            more.append(name)
        else:
            shown.append(name)
            if prefix is not None:
                prefixes.add(prefix)
    return shown, more


def sexagesimal(degrees, ra=False):
    value = Decimal(str(degrees))
    sign = "" if ra else ("−" if value < 0 else "+")
    seconds = abs(value) * (240 if ra else 3600)
    seconds = seconds.quantize(Decimal("0.01") if ra else Decimal("0.1"))
    if ra:
        seconds %= 86400
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return (
        f"{sign}{int(hours):02}:{int(minutes):02}:{seconds:05.2f}"
        if ra
        else f"{sign}{int(hours):02}:{int(minutes):02}:{seconds:04.1f}"
    )


def coordinates(star, defaults):
    selected = star.get("simbad", {}).get("selected", {}).get("coordinates", {})
    if (
        star.get("simbad", {}).get("status") == "matched"
        and "ra" in selected
        and "dec" in selected
    ):
        ra, dec = selected["ra"]["value"], selected["dec"]["value"]
        source = "SIMBAD"
    elif (
        defaults.get("ra")
        and defaults.get("dec")
        and all("value" in defaults[k]["standard"] for k in ("ra", "dec"))
    ):
        ra, dec = (defaults[k]["standard"]["value"] for k in ("ra", "dec"))
        source = " / ".join(
            dict.fromkeys(
                source_view(
                    defaults[k]["source"], star["sources"][defaults[k]["source"]]
                )["label"]
                for k in ("ra", "dec")
            )
        )
    else:
        return None
    ra_text = sexagesimal(ra, True)
    dec_text = sexagesimal(dec)
    return {
        "ra": str(ra),
        "dec": str(dec),
        "text": f"RA {ra_text}  Dec {dec_text} ({source})",
        "copy": f"{ra_text} {dec_text.replace('−', '-')}",
    }


def simbad_summary(star, provenance):
    simbad = star.get("simbad", {})
    if simbad.get("status") != "matched":
        return None
    selected = simbad.get("selected") or {}
    clean_main_id = " ".join((selected.get("main_id") or "").split())
    main_id = (
        clean_main_id
        if clean_main_id and name_key(clean_main_id) != name_key(star["display_name"])
        else ""
    )
    object_type = (selected.get("object_type") or "").strip()
    spectral_type = ((selected.get("spectral_type") or {}).get("value") or "").strip()
    photometry = []
    for item in sorted(
        (
            p
            for p in selected.get("photometry") or []
            if p.get("band") and p.get("value") is not None
        ),
        key=lambda p: (BAND_ORDER_INDEX.get(p["band"], len(BAND_ORDER)), p["band"]),
    ):
        try:
            mag = Decimal(str(item["value"]))
        except InvalidOperation:
            continue
        if not mag.is_finite():
            continue
        mag = mag.quantize(Decimal("0.01"))
        if mag == 0:
            mag = Decimal("0.00")
        photometry.append(f"{item['band']} {str(mag).replace('-', '−')}")
    queried = simbad.get("last_queried_at")
    archived_date = ""
    if queried:
        stamp = datetime.fromisoformat(queried)
        archived_date = (
            stamp.replace(tzinfo=stamp.tzinfo or UTC).astimezone(UTC).date().isoformat()
        )
    matched_by_position = (
        provenance.get("simbad", {}).get("status") == "matched"
        and provenance["simbad"].get("method") == "coordinates"
    )
    if not any((main_id, object_type, spectral_type, photometry, matched_by_position)):
        return None
    parts = []
    if main_id:
        parts.append(main_id)
    if object_type:
        parts.append(f"Type {object_type}")
    if spectral_type:
        parts.append(f"SpT {spectral_type}")
    if matched_by_position:
        parts.append("matched by position")
    return {
        "label": f"SIMBAD ({archived_date})" if archived_date else "SIMBAD archive",
        "main_id": main_id,
        "object_type": object_type,
        "spectral_type": spectral_type,
        "photometry": photometry,
        "matched_by_position": matched_by_position,
        "archived_date": archived_date,
        "summary": " · ".join(parts),
        "photometry_text": " · ".join(photometry),
    }


def spectral_class(raw):
    """Map a raw SIMBAD spectral type string to a standard broad class."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    if re.match(r"^sd", cleaned, re.IGNORECASE):
        return "Subdwarf (sd)"
    if re.match(r"^D(?:[ABCOQZ0-9]|$)", cleaned):
        return "White dwarf (D)"
    if re.match(r"^(?:CEMP|C[- ]|CH|CN|C[0-9]|C$)", cleaned):
        return "Carbon / CEMP"
    match = re.match(r"^([OBAFGKM])", cleaned)
    if match:
        return match[1]
    return "Other"


def filter_options(rows, field, order):
    """Return present filter options in canonical order, with Unclassified last."""
    present = {row[field] for row in rows if row.get(field)}
    ordered = [item for item in order if item in present]
    extras = sorted(present - set(order))
    options = [*ordered, *extras]
    if any(not row.get(field) for row in rows):
        options.append(UNCLASSIFIED)
    return options


def linked_by_position(star, provenance):
    nodes = {
        f"{source}#{record}"
        for source, data in star["sources"].items()
        for record in data["records"]
    }
    return any(
        a.get("method") == "coordinates"
        and a.get("accepted") is True
        and a.get("left") in nodes
        and a.get("right") in nodes
        and a["left"].split("#")[0] != a["right"].split("#")[0]
        for a in provenance.get("associations", [])
    )


def cutout_view(slug, entry):
    if not entry:
        return None
    fov = float(entry["fov_arcmin"])
    fov_text = f"{int(fov)}" if fov.is_integer() else f"{fov:g}"
    fov_label = f"{fov_text}′ × {fov_text}′"
    scale_arcsec = fov * 60.0 / 4.0
    scale_text = (
        f"{int(scale_arcsec)}" if scale_arcsec.is_integer() else f"{scale_arcsec:g}"
    )
    survey = str(entry.get("survey_label") or entry.get("hips") or "Survey cutout")
    fetched_date = ""
    if entry.get("fetched_at"):
        stamp = datetime.fromisoformat(entry["fetched_at"])
        fetched_date = (
            stamp.replace(tzinfo=stamp.tzinfo or UTC).astimezone(UTC).date().isoformat()
        )
    meta_parts = ["N up, E left"]
    if entry.get("coord_source"):
        meta_parts.append(str(entry["coord_source"]))
    if fetched_date:
        meta_parts.append(fetched_date)
    return {
        "src": f"cutouts/{slug}.jpg",
        "survey": survey,
        "fov_arcmin": fov,
        "fov_label": fov_label,
        "scale_label": f"{scale_text}″",
        "scale_fraction": 0.25,
        "caption": f"{survey} · {fov_label}",
        "meta": " · ".join(meta_parts),
    }


def star_view(star, provenance, repository, *, cutout=None):
    slug = star["slug"]
    quantities = {q["quantity"]: q["values"] for q in star["quantities"]}
    defaults = {key: choose(values) for key, values in quantities.items()}
    latest = {}
    for key, label, unit, _ in QUANTITIES:
        value = defaults.get(key)
        if value:
            count = sum(
                v["source"] == value["source"] and v["attribution"] == "own"
                for v in quantities[key]
            )
            latest[key] = value_view(value, star["sources"], count)
    columns = [
        {"key": key, "label": label, "unit": unit}
        for key, label, unit, _ in QUANTITIES
        if key in quantities
    ]
    literature = []
    for source in sorted(star["sources"], key=arxiv_order, reverse=True):
        cells = {}
        for column in columns:
            values = [v for v in quantities[column["key"]] if v["source"] == source]
            own = [v for v in values if v["attribution"] == "own"]
            representative = choose(own)
            # Undervivable own values remain visible in Literature only.
            if representative is None and own:
                representative = own[0]
            others = [v for v in own if v is not representative]
            extra = [v for v in values if v["attribution"] != "own"]
            cells[column["key"]] = {
                "main": value_view(representative, star["sources"], len(own))
                if representative
                else None,
                "others": [value_view(v, star["sources"]) for v in others],
                "more_label": f"+{len(others)}" if others else "",
                "extra": [value_view(v, star["sources"]) for v in extra],
                "extra_label": f"+{len(extra)} quoted / not comparable"
                if extra
                else "",
            }
        literature.append(
            {
                "source": source_view(source, star["sources"][source]),
                "cells": cells,
                "has_own_values": any(
                    cell["main"] is not None for cell in cells.values()
                ),
                "has_values": any(
                    cell["main"] is not None or cell["extra"] for cell in cells.values()
                ),
            }
        )
    names = aliases(star)
    gaia = gaia_id(star, names)
    header_names, more_names = header_aliases(visible_aliases(names, gaia))
    coords = coordinates(star, defaults)
    simbad = simbad_summary(star, provenance)
    raw_spt = simbad["spectral_type"] if simbad else ""
    view = {
        "name": star["display_name"],
        "slug": slug,
        "aliases": header_names,
        "more_aliases": more_names,
        "alias_more_label": f"+{len(more_names)} more",
        "gaia": gaia,
        "gaia_line": f"Gaia DR3 {gaia}"
        if gaia
        and not re.fullmatch(
            rf"\s*Gaia\s*DR3\s*{re.escape(gaia)}\s*",
            star["display_name"],
            re.IGNORECASE,
        )
        else "",
        "coordinates": coords,
        "position_note": linked_by_position(star, provenance),
        "simbad": simbad,
        "cutout": cutout_view(slug, cutout),
        "latest": latest,
        "columns": columns,
        "literature": literature,
        "literature_defaults": {
            "show_quoted": not any(p["has_own_values"] for p in literature),
            "show_empty": not any(p["has_values"] for p in literature),
        },
        "literature_identity_columns": [
            {"key": "year", "label": "Year"},
            {"key": "paper", "label": "Paper"},
        ],
        "download": f"downloads/{slug}.json",
        "issue_url": repository.rstrip("/")
        + "/issues/new?"
        + urlencode({"title": f"Catalog correction: {star['display_name']}"}),
        "data_version": star["data_version"],
    }
    search_names = [
        star["display_name"],
        gaia,
        *names,
        *[i["value"] for i in star["identifiers"]],
    ]
    home_values = {}
    for key in HOME_KEYS:
        if key not in latest:
            home_values[key] = None
            continue
        standard = defaults[key]["standard"]
        number = next(
            standard[f]
            for f in ("value", "lower_bound", "upper_bound")
            if f in standard
        )
        home_values[key] = {
            "display": latest[key]["display"],
            "tooltip": latest[key]["tooltip"],
            "sort_group": 0 if "value" in standard else 1,
            "sort_value": Decimal(number),
        }
    row = {
        "name": star["display_name"],
        "slug": slug,
        "search": " ".join(search_key(name) for name in search_names),
        "spectral_type": raw_spt,
        "spectral_class": spectral_class(raw_spt),
        "papers": len(star["sources"]),
        "first": min(arxiv_order(s)[0] for s in star["sources"]),
        "values": home_values,
    }
    csv = {
        "slug": slug,
        "name": star["display_name"],
        "aliases": "; ".join(names),
        "gaia_dr3_id": gaia,
        "ra_deg": coords["ra"] if coords else "",
        "dec_deg": coords["dec"] if coords else "",
        "papers": row["papers"],
        "first": row["first"],
    }
    for key, _, _, stem in QUANTITIES:
        value = defaults.get(key)
        standard = value["standard"] if value else {}
        for field in NUMERIC_FIELDS:
            csv[stem if field == "value" else f"{stem}_{field}"] = standard.get(
                field, ""
            )
        csv[f"{stem}_limit"] = (
            "range"
            if "lower_bound" in standard and "upper_bound" in standard
            else ">"
            if "lower_bound" in standard
            else "<"
            if "upper_bound" in standard
            else ""
        )
        for field in ("lower_inclusive", "upper_inclusive", "approximate"):
            csv[f"{stem}_{field}"] = (
                str(standard[field]).lower() if field in standard else ""
            )
        csv[f"{stem}_source"] = value["source"] if value else ""
    return view, row, csv


def _escape_bibtex(text):
    clean = " ".join(text.split())
    return re.sub(r"(?<!\\)([&%#])", r"\\\1", clean)


def _bibtex_key(key, source):
    author = source["authors"][0] if source.get("authors") else "Unknown"
    parts = author.split()
    surname = author.split(",", 1)[0] if "," in author else parts[-1]
    ascii_surname = (
        unicodedata.normalize("NFKD", surname).encode("ascii", "ignore").decode("ascii")
    )
    surname_token = re.sub(r"[^A-Za-z0-9]+", "", ascii_surname) or "Paper"
    year = arxiv_order(key)[0]
    bare = re.sub(r"v\d+$", "", key).rsplit("/", 1)[-1]
    id_token = re.sub(r"[^A-Za-z0-9]+", "_", bare).strip("_")
    return f"{surname_token}{year}_{id_token}"


def bibtex_entry(key, source):
    """Render a deterministic arXiv BibTeX entry for a catalog paper."""
    authors = " and ".join(_escape_bibtex(a) for a in source.get("authors") or [])
    if not authors:
        authors = "Unknown author"
    title = _escape_bibtex(source["title"])
    year = arxiv_order(key)[0]
    eprint = re.sub(r"v\d+$", "", key)
    url = "https://arxiv.org/abs/" + key
    cite_key = _bibtex_key(key, source)
    return (
        f"@article{{{cite_key},\n"
        f"  author = {{{authors}}},\n"
        f"  title = {{{{{title}}}}},\n"
        f"  year = {{{year}}},\n"
        f"  eprint = {{{eprint}}},\n"
        "  archivePrefix = {arXiv},\n"
        f"  url = {{{url}}}\n"
        "}"
    )


def _authors_display(authors):
    if not authors:
        return "Unknown author"
    cleaned = [" ".join(a.split()) for a in authors]
    if len(cleaned) <= 3:
        return ", ".join(cleaned)
    return ", ".join(cleaned[:3]) + " et al."


def papers_view(paper_count, star_count, contributing):
    """Build the public Papers page view from contributing star sources."""
    ordered = sorted(contributing, key=arxiv_order, reverse=True)
    papers = []
    for rank, key in enumerate(ordered):
        entry = contributing[key]
        source = entry["source"]
        info = source_view(key, source)
        stars = sorted(
            entry["stars"], key=lambda item: (item["name"].casefold(), item["name"])
        )
        bare_id = re.sub(r"v\d+$", "", key)
        authors_list = source.get("authors") or []
        search_terms = [
            key,
            bare_id,
            str(info["year"]),
            info["short"],
            info["title"],
            *authors_list,
        ]
        papers.append(
            {
                "id": key,
                "year": info["year"],
                "order": len(ordered) - rank,
                "short": info["short"],
                "label": info["label"],
                "authors": _authors_display(authors_list),
                "title": info["title"],
                "url": info["url"],
                "pdf_url": source["pdf_url"],
                "star_count": len(stars),
                "stars": stars,
                "bibtex": bibtex_entry(key, source),
                "search": " ".join(search_key(term) for term in search_terms),
            }
        )
    return {
        "title": "Papers",
        "paper_count": paper_count,
        "contributing_papers": len(papers),
        "star_count": star_count,
        "papers": papers,
    }


def rank_home_values(rows):
    """Send integer ranks so browser sorting preserves the exact Decimal ordering."""
    for key in HOME_KEYS:
        cells = [r["values"][key] for r in rows if r["values"][key] is not None]
        ranks = {v: i for i, v in enumerate(sorted({c["sort_value"] for c in cells}))}
        for cell in cells:
            cell["sort_value"] = ranks[cell["sort_value"]]
