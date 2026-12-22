"""Lets `python -m pitstore` do the same as `pitstore`."""

from pitstore.cli import app

app(prog_name="pitstore")
