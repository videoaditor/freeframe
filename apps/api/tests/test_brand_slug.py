"""The AutoReview brand slug rule: the same vectors as the portal's `brandSlugFromName` test (company-brand-registry.test.ts)."""
import time

import pytest

from apps.api.services.brand_slug import brand_slug_from_name, free_brand_slug

PORTAL_VECTORS = [
    ("Forward Health GmbH", "forward-health"),
    ("Freiheit Media", "freiheit-media"),
    ("Glow25 / DailyRituals", "glow25"),
    ("mammaly (Peturo GmbH)", "mammaly"),
    ("Vital Growth UG", "vital-growth"),
    ("Vital Growth UG haftungsbeschränkt", "vital-growth"),
    ("smart.engineered GmbH & Co. KG", "smart-engineered"),
    ("Sassy Saints B.V.", "sassy-saints"),
    ("VideoAditor OÜ", "videoaditor"),
    ("Fabio Bär", "fabio-baer"),
    ("Dichter & Denker", "dichter-denker"),
    ("Noaré", "noare"),
    ("LUFIP", "lufip"),
    ("Peaq Skin", "peaq-skin"),
    ("K&O Solutions Limited", "k-o-solutions"),
    ("Keller Gesundheitspflege GmbH", "keller-gesundheitspflege"),
    ("  Anuj   Kotecha ", "anuj-kotecha"),
    ("GmbH", "gmbh"),
    ("!!!", ""),
    ("Acme GmbH GmbH", "acme"),
    ("Siemens AG", "siemens"),
    ("Foo(Bar)Baz", "foo-baz"),
    ("İstanbul Kebab", "istanbul-kebab"),
    ("ŸES Brand", "yes-brand"),
    ("ÉCOLE Ä", "ecole-ae"),
    ("Hello Ou", "hello-ou"),
    ("My Workspace", "my-workspace"),
    ("Trailing Dot Ltd.", "trailing-dot"),
]


@pytest.mark.parametrize("name,want", PORTAL_VECTORS)
def test_portal_vectors(name, want):
    assert brand_slug_from_name(name) == want


@pytest.mark.parametrize("name,want", [("", ""), ("Größe Öl Übermut", "groesse-oel-uebermut"), ("Glow Wand", "glow-wand"),
                                       ("Acme GmbH\n", "acme"), ("Acme﻿GmbH", "acme")])
def test_edge_cases(name, want):
    assert brand_slug_from_name(name) == want


def test_huge_name_is_capped_and_fast():
    t0 = time.monotonic()
    slug = brand_slug_from_name("a" + " gmbh" * 200_000 + " x")
    assert time.monotonic() - t0 < 0.2
    assert len(slug) <= 200


def test_cap_counts_utf16_units_like_js():
    # 199 letters + an emoji (2 UTF-16 units): JS slice(0, 200) cuts the pair, leaving a non-slug character.
    assert brand_slug_from_name("a" * 199 + "😀b") == "a" * 199


def test_free_slug_takes_next_suffix():
    taken = {"acme", "acme-2"}
    assert free_brand_slug("acme", taken.__contains__) == "acme-3"
    assert free_brand_slug("new", taken.__contains__) == "new"
    assert free_brand_slug("", taken.__contains__) == "brand"
