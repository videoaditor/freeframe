"""The AutoReview brand slug a brand name gives: a 1:1 port of the portal's `brandSlugFromName`.

One rule for every system that keys a brand by slug (aditor-portal `database.ts`, the company DB's
`company.brand_slug_from_name`, the brain's vault pages). Change them together; the test vectors in
tests/test_brand_slug.py are the portal's. Steps: cap the name at 200 UTF-16 units, fold dotted İ,
lower-case, cut a "/ alias" tail, turn "(owner)" parentheticals into a separator, fold umlauts and
accents, strip the trailing run of legal-entity suffixes, keep a-z0-9 joined by single dashes.
"""
import re
from typing import Callable

SLUG_MAX_INPUT = 200
_ACCENTS = str.maketrans("àáâãåāèéêëēìíîïòóôõøōùúûūýÿñçčšžł", "aaaaaaeeeeeiiiioooooouuuuyynccszl")
# JavaScript's `\s` (Python's differs: no ﻿, but \x1c-\x1f).
_WS = "[\t\n\v\f\r    -     　﻿]"
# `\Z`, not `$`: JS `$` (no m flag) never matches before a trailing newline, Python's does.
_LEGAL_SUFFIXES = re.compile(
    rf"({_WS}+(gmbh{_WS}*&{_WS}*co\.?{_WS}*kg|co\.?{_WS}*kg|ug{_WS}+haftungsbeschr(ae|a)nkt|gmbh|ug|ag|kg"
    rf"|e\.{_WS}*k\.|b\.?{_WS}*v\.?|ltd\.?|limited|llc|inc\.?|corp\.?|gbr|oue)\.?)+{_WS}*\Z")


def _js_slice(name: str, limit: int) -> str:
    """`name.slice(0, limit)` in UTF-16 units; a cut surrogate pair stays one non-slug character."""
    units = name.encode("utf-16-le", "surrogatepass")[: limit * 2]
    return units.decode("utf-16-le", "replace")


def brand_slug_from_name(name: str) -> str:
    """The brand slug a name gives ("" when no letters or digits are left)."""
    v = _js_slice(name, SLUG_MAX_INPUT).replace("İ", "i").lower()
    v = re.sub(r"\([^)]*\)", " ", v.split("/")[0])
    v = v.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    v = _LEGAL_SUFFIXES.sub("", v.translate(_ACCENTS))
    return re.sub(r"^-+|-+$", "", re.sub(r"[^a-z0-9]+", "-", v))


def free_brand_slug(base: str, taken: Callable[[str], bool]) -> str:
    """`base`, then `base-2`, `base-3` ... whichever is not taken ("brand" when `base` is empty), like the portal's `freeBrandSlug`."""
    root = base or "brand"
    slug, suffix = root, 2
    while taken(slug):
        slug, suffix = f"{root}-{suffix}", suffix + 1
    return slug
