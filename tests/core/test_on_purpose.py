"""Temporary: shows that one failing test turns the last job red."""


def test_fails_on_purpose() -> None:
    assert 1 == 2
