"""Unit tests for standardise module."""

import pytest

from src.standardise import initialize, standardise_authors


def test_initialize_empty():
    assert initialize("") == ""
    assert initialize(None) == ""


def test_initialize_single_name():
    assert initialize("Smith") == "Smith, "


@pytest.mark.parametrize(
    ("authors", "expected"),
    [
        (None, ""),
        ("", ""),
        ("John Smith", "Smith, J."),
        ("John Paul Smith", "Smith, J. P."),
        ("John Smith and Jane Doe", "Smith, J., Doe, J."),
        ("Jane McCormick", "McCormick, J."),
        ("Ann MacDonald", "MacDonald, A."),
        ("Jan de Boer", "de Boer, J."),
        ("J van der Meer", "van der Meer, J."),
        ("Anna Van der Meer", "Van der Meer, A."),
        ("de Boer", "de Boer"),
        ("Van Morrison", "Morrison, V."),
        ("Sean O'Brien", "O'Brien, S."),
        ("Anne Smith-Jones", "Smith-Jones, A."),
        ("Josée Nuñez-García", "Nuñez-García, J."),
        ("Élise Côté", "Côté, É."),
        ("Wang Wang", "Wang, W."),
        ("Y Wang and Y Wang", "Wang, Y., Wang, Y."),
        ("J J Smith", "Smith, J. J."),
        ("JL Rummer", "Rummer, J. L."),
        ("J.L. Rummer", "Rummer, J. L."),
        ("Jodie L. Rummer", "Rummer, J. L."),
        ("J-P Gattuso", "Gattuso, J. P."),
        ("Jean-Pierre Gattuso", "Gattuso, J."),
        ("JODIE RUMMER", "Rummer, J."),
        ("jodie rummer", "Rummer, J."),
        ("Wei LI", "Li, W."),
        ("Anh LE", "Le, A."),
        ("Jane Doe and ...", "Doe, J., ..."),
        ("Madonna and Jane Doe", "Madonna, Doe, J."),
    ],
)
def test_standardise_authors(authors, expected):
    assert standardise_authors(authors) == expected
