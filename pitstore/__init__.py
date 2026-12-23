"""A point-in-time data store for quant research.

Every row says what period it describes and when it became known, so a query
"as of" a moment never sees anything that was published later.
"""

from importlib.metadata import version

from pitstore.rosetta import refuse

refuse()  # before any module loads Polars, and for scripts and notebooks too

__version__ = version("pitstore")
