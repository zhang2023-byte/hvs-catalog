"""Deterministic 3-layer Decimal standard-unit conversion pipeline (zero LLM, zero float)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from ..science import LiteratureContribution
from .models import StandardValue, UnstandardizedValue

_NUMERIC_FIELDS = (
    "value",
    "error",
    "lower_error",
    "upper_error",
    "lower_bound",
    "upper_bound",
)
_PLAIN_NUMBER = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_THOUSANDS_NUMBER = re.compile(r"^[+-]?\d{1,3}(?:,\d{3})+(?:\.\d*)?$")
_SCIENTIFIC_EXPONENT = re.compile(
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:×|\\times)\s*10\s*\^\s*\{?([+-]?\d+)\}?"
)
_APPROX_PREFIXES = (r"\simeq", r"\approx", r"\sim", "≃", "≈", "∼", "~")

_DIMENSIONAL_FAMILIES: dict[str, tuple[str, dict[str, str]]] = {
    "radial_velocity": (
        "km/s",
        {"km/s": "1", "km/sec": "1", "kms-1": "1", "m/s": "0.001", "ms-1": "0.001"},
    ),
    "galactic_rest_frame_velocity": (
        "km/s",
        {"km/s": "1", "km/sec": "1", "kms-1": "1", "m/s": "0.001", "ms-1": "0.001"},
    ),
    "distance": ("kpc", {"kpc": "1", "pc": "0.001", "Mpc": "1000"}),
    "galactocentric_radius": ("kpc", {"kpc": "1", "pc": "0.001", "Mpc": "1000"}),
    "ra": (
        "deg",
        {
            "deg": "1",
            "degree": "1",
            "degrees": "1",
            "°": "1",
            "deg±mas": "1",
            "hourangle": "15",
        },
    ),
    "dec": (
        "deg",
        {
            "deg": "1",
            "degree": "1",
            "degrees": "1",
            "°": "1",
            "deg±mas": "1",
        },
    ),
    "parallax": (
        "mas",
        {
            "mas": "1",
            "arcsec": "1000",
            "arcsecond": "1000",
            "μas": "0.001",
            "uas": "0.001",
        },
    ),
    "proper_motion_ra": (
        "mas/yr",
        {
            "mas/yr": "1",
            "masyr-1": "1",
            "mas/year": "1",
            "masyear-1": "1",
            "arcsec/yr": "1000",
            "arcsecyr-1": "1000",
        },
    ),
    "proper_motion_dec": (
        "mas/yr",
        {
            "mas/yr": "1",
            "masyr-1": "1",
            "mas/year": "1",
            "masyear-1": "1",
            "arcsec/yr": "1000",
            "arcsecyr-1": "1000",
        },
    ),
    "bound_probability": (
        "1",
        {"": "1", "1": "1", "dimensionless": "1", "%": "0.01", "percent": "0.01"},
    ),
    "unbound_probability": (
        "1",
        {"": "1", "1": "1", "dimensionless": "1", "%": "0.01", "percent": "0.01"},
    ),
}

_HMS_UNITS = frozenset({"hms", "h:m:s", "hh:mm:ss"})
_DMS_UNITS = frozenset({"dms", "d:m:s", "dd:mm:ss"})


@dataclass(frozen=True)
class StandardizedPaper:
    """Single-pass per-paper standardization results indexed by (star, qty, val)."""

    values: dict[tuple[int, int, int], StandardValue]
    unstandardized: list[UnstandardizedValue]


def _clean_unit(text: str | None) -> str:
    unit = (text or "").strip().replace("−", "-")
    for wrapper in (r"\mathrm", r"\textrm", r"\text"):
        unit = unit.replace(wrapper, "")
    for token in ("$", "{", "}", "^", " ", r"\,", r"\;", r"\!", r"\ "):
        unit = unit.replace(token, "")
    unit = unit.replace("<sup>", "").replace("</sup>", "")
    return unit.replace("⁻¹", "-1").replace("⁻²", "-2")


def _parse_number(text: str) -> tuple[Decimal, bool]:
    cleaned = text.strip().strip("$").strip().replace("−", "-")
    approximate = False
    for prefix in _APPROX_PREFIXES:
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
            approximate = True
            break
    if _THOUSANDS_NUMBER.fullmatch(cleaned):
        cleaned = cleaned.replace(",", "")
    exp_match = _SCIENTIFIC_EXPONENT.fullmatch(cleaned)
    if exp_match:
        cleaned = f"{exp_match[1]}e{exp_match[2]}"
    if not _PLAIN_NUMBER.fullmatch(cleaned):
        raise ValueError("Ambiguous numerical expression.")
    return Decimal(cleaned), approximate


def _parse_sexagesimal(text: str, *, hours: bool) -> Decimal:
    cleaned = text.strip().strip("$").strip().replace("−", "-")
    # Normalize astronomical LaTeX superscripts (`9^h07^m45^s.0`) and post-unit decimals (`20s.85`).
    cleaned = cleaned.replace("{", "").replace("}", "")
    cleaned = re.sub(r"\^\s*([hHdDmMsS])", r"\1", cleaned)
    cleaned = re.sub(r"(\d+)\s*[sS]\.([0-9]+)", r"\1.\2s", cleaned)
    cleaned = re.sub(r"(\d+)\s*[″\"]\.([0-9]+)", r"\1.\2\"", cleaned)
    cleaned = re.sub(r"[hHdD°mM′'sS″\"]", " ", cleaned).replace(":", " ")
    parts = cleaned.split()
    if len(parts) != 3 or any(not _PLAIN_NUMBER.fullmatch(part) for part in parts):
        raise ValueError("Not an unambiguous sexagesimal angle.")
    first, minute, second = (Decimal(part) for part in parts)
    if minute < 0 or minute >= 60 or second < 0 or second >= 60:
        raise ValueError("Invalid sexagesimal component.")
    sign = Decimal(-1) if parts[0].startswith("-") else Decimal(1)
    return (
        sign
        * (abs(first) + minute / Decimal(60) + second / Decimal(3600))
        * (Decimal(15) if hours else Decimal(1))
    )


def _looks_sexagesimal(text: str) -> bool:
    return (
        ":" in text
        or len(text.split()) == 3
        or bool(re.search(r"\d\s*\^?\s*[hHdD°]", text))
    )


def standardize_value(
    quantity: str,
    value: Mapping[str, Any] | Any,
) -> tuple[StandardValue | None, str | None]:
    """Convert one reported quantity value to its standard unit (Fail-Closed).

    Returns `(StandardValue, None)` on success, or `(None, reason)` if any unit or
    numeric component is unsupported or ambiguous.
    """
    source: Mapping[str, Any] = (
        value.model_dump(mode="python") if hasattr(value, "model_dump") else value
    )
    family = _DIMENSIONAL_FAMILIES.get(quantity)
    if family is None:
        return None, f"Unknown quantity {quantity!r}."
    target_unit, factors = family
    raw_unit = source.get("unit")
    unit = _clean_unit(raw_unit)

    factor = factors.get(unit)
    sexagesimal = False
    if (quantity == "ra" and unit.casefold() in _HMS_UNITS) or (
        quantity == "dec" and unit.casefold() in _DMS_UNITS
    ):
        sexagesimal = True
    elif (quantity == "ra" and unit.casefold() in _DMS_UNITS) or (
        quantity == "dec" and unit.casefold() in _HMS_UNITS
    ):
        return None, f"Incompatible angular unit {raw_unit!r} for {quantity}."

    if factor is None and not sexagesimal:
        return None, f"Unsupported unit {raw_unit!r} for {quantity}."

    result: dict[str, Any] = {"unit": target_unit, "approximate": False}
    try:
        with localcontext() as ctx:
            ctx.prec = 28
            for field in _NUMERIC_FIELDS:
                text = source.get(field)
                if text is None:
                    continue
                if not isinstance(text, str):
                    return None, f"Non-string numeric field {field!r}."
                if sexagesimal or (
                    quantity in {"ra", "dec"}
                    and unit in {"hourangle", "deg"}
                    and _looks_sexagesimal(text)
                ):
                    if quantity == "dec" and (
                        unit == "hourangle" or re.search(r"[hH]", text)
                    ):
                        return None, "Declination cannot use hours."
                    is_hours = unit.casefold() in _HMS_UNITS or unit == "hourangle"
                    number = _parse_sexagesimal(text, hours=is_hours)
                    approximate = False
                else:
                    number, approximate = _parse_number(text)
                    if unit == "deg±mas" and field in {
                        "error",
                        "lower_error",
                        "upper_error",
                    }:
                        number /= Decimal(3600000)
                    else:
                        assert factor is not None
                        number *= Decimal(factor)
                result[field] = format(number, "f")
                result["approximate"] = bool(result["approximate"] or approximate)
            for field in ("lower_inclusive", "upper_inclusive"):
                if source.get(field) is not None:
                    result[field] = source[field]
    except (ValueError, InvalidOperation) as exc:
        return None, str(exc)

    return StandardValue.model_validate(result), None


def standardize_paper(
    paper_key: str,
    contribution: LiteratureContribution,
) -> StandardizedPaper:
    """Single-pass per-paper standard-unit conversion and diagnostic collection."""
    values: dict[tuple[int, int, int], StandardValue] = {}
    unstandardized: list[UnstandardizedValue] = []
    for star_idx, star in enumerate(contribution.stars):
        for qty_idx, qty in enumerate(star.quantities):
            for val_idx, val in enumerate(qty.values):
                std, reason = standardize_value(qty.quantity, val)
                if std is not None:
                    values[(star_idx, qty_idx, val_idx)] = std
                else:
                    unstandardized.append(
                        UnstandardizedValue(
                            paper=paper_key,
                            path=f"/stars/{star_idx}/quantities/{qty_idx}/values/{val_idx}",
                            quantity=qty.quantity,
                            value=val.value,
                            unit=val.unit,
                            reason=reason or "Unable to standardize value.",
                        )
                    )
    return StandardizedPaper(values=values, unstandardized=unstandardized)
