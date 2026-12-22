"""Renew the hashes. Read the package's docstring before committing the result."""

import json

from tests.golden import HASHES, compute

HASHES.write_text(json.dumps(compute(), indent=2, sort_keys=True) + "\n")
print(HASHES.read_text(), end="")
