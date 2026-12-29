"""Path-based FastMCP 4 wrapper for the Gemini Notebook REST API v1."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("zotero-gemini-notebook-mcp")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0+unknown"
