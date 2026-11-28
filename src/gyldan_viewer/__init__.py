"""Open a Gyld project stored in a Gyldan catalog in a web browser."""

from importlib.metadata import PackageNotFoundError, version as _version

try:
    __version__ = _version("gyldan-viewer")
except PackageNotFoundError:  # running from a source checkout
    __version__ = "0.0.0"
