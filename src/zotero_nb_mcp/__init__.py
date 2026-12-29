"""Path-based FastMCP 4 wrapper for the Gemini Notebook REST API v1."""

from importlib.metadata import PackageNotFoundError as _PackageNotFoundError
from importlib.metadata import version as _version

try:
    __version__ = _version("zotero-gemini-notebook-mcp")
except _PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0+unknown"
