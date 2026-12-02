"""
Central capability registry for splitters and converters.

Usage
-----
Decorate each splitter method with @register_splitter and each converter
class with @register_converter. The registry then exposes get_capabilities()
which is served by the /api/capabilities endpoint — no frontend changes
needed when new strategies or libraries are added.

Example
-------
    @register_splitter(library="langchain", strategy="token", label="Token")
    def _split_token(self, request): ...

    @register_converter(name="pymupdf", label="PyMuPDF", description="Fast, lightweight")
    class PyMuPDFConverter(PDFConverter): ...
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class SplitterStrategyMeta:
    strategy: str          # enum value, e.g. "token"
    label: str             # human-readable, e.g. "Token"
    description: str = ""


@dataclass
class SplitterLibraryMeta:
    library: str           # enum value, e.g. "langchain"
    label: str             # human-readable, e.g. "LangChain"
    strategies: List[SplitterStrategyMeta] = field(default_factory=list)


@dataclass
class ConverterMeta:
    name: str              # enum value, e.g. "pymupdf"
    label: str             # human-readable, e.g. "PyMuPDF"
    description: str = ""


@dataclass
class ChunkerMeta:
    name: str              # enum value, e.g. "docling_hybrid"
    label: str             # human-readable, e.g. "Docling HybridChunker"
    description: str = ""
    # Map name → callable returning a Chunker instance (lazy import).
    factory: object = None


# ---------------------------------------------------------------------------
# Registry singleton
# ---------------------------------------------------------------------------


class _CapabilityRegistry:
    """Singleton that accumulates registered splitters and converters."""

    def __init__(self) -> None:
        # library_key → SplitterLibraryMeta
        self._splitters: Dict[str, SplitterLibraryMeta] = {}
        # converter_name → ConverterMeta
        self._converters: Dict[str, ConverterMeta] = {}
        # chunker_name → ChunkerMeta
        self._chunkers: Dict[str, "ChunkerMeta"] = {}
        # converter_name → its class (kept apart from the metadata /capabilities serves)
        self._converter_classes: Dict[str, type] = {}

    # ------------------------------------------------------------------
    # Registration API
    # ------------------------------------------------------------------

    def add_splitter_strategy(
        self,
        library: str,
        library_label: str,
        strategy: str,
        label: str,
        description: str = "",
    ) -> None:
        if library not in self._splitters:
            self._splitters[library] = SplitterLibraryMeta(
                library=library, label=library_label
            )
        lib_meta = self._splitters[library]
        # Avoid duplicates
        if not any(s.strategy == strategy for s in lib_meta.strategies):
            lib_meta.strategies.append(
                SplitterStrategyMeta(strategy=strategy, label=label, description=description)
            )

    def add_converter(
        self,
        name: str,
        label: str,
        description: str = "",
    ) -> None:
        if name not in self._converters:
            self._converters[name] = ConverterMeta(
                name=name, label=label, description=description
            )

    def add_chunker(
        self,
        name: str,
        label: str,
        factory,
        description: str = "",
    ) -> None:
        if name not in self._chunkers:
            self._chunkers[name] = ChunkerMeta(
                name=name, label=label, description=description, factory=factory,
            )

    def get_converter(self, name: str):
        """The registered converter class for ``name``, or None."""
        return self._converter_classes.get(name)

    def get_chunker(self, name: str):
        """Return a new chunker instance, or None if unknown."""
        meta = self._chunkers.get(name)
        if meta is None or meta.factory is None:
            return None
        return meta.factory()

    # ------------------------------------------------------------------
    # Query API
    # ------------------------------------------------------------------

    def get_capabilities(self) -> Dict[str, Any]:
        """Return the full capabilities dict served to the frontend."""
        return {
            "splitters": [
                {
                    "library": lib.library,
                    "label": lib.label,
                    "strategies": [
                        {
                            "strategy": s.strategy,
                            "label": s.label,
                            "description": s.description,
                        }
                        for s in lib.strategies
                    ],
                }
                for lib in self._splitters.values()
            ],
            "converters": [
                {
                    "name": c.name,
                    "label": c.label,
                    "description": c.description,
                }
                for c in self._converters.values()
            ],
        }

    def get_chunker_capabilities(self) -> Dict[str, Any]:
        """Return chunker capabilities served at /chunk/capabilities."""
        return {
            "chunkers": [
                {"name": c.name, "label": c.label, "description": c.description}
                for c in self._chunkers.values()
            ],
        }


# Module-level singleton — import this everywhere.
registry = _CapabilityRegistry()


# ---------------------------------------------------------------------------
# Decorators
# ---------------------------------------------------------------------------


def register_splitter(
    library: str,
    library_label: str,
    strategy: str,
    label: str,
    description: str = "",
):
    """Decorator for splitter *methods* — registers the strategy on import.

    Apply to the individual strategy methods inside a TextSplitter subclass::

        @register_splitter(
            library="langchain", library_label="LangChain",
            strategy="token", label="Token",
            description="Splits on token boundaries via tiktoken.",
        )
        def _split_token(self, request: ChunkRequest) -> List[ChunkItem]:
            ...
    """
    def decorator(fn):
        registry.add_splitter_strategy(
            library=library,
            library_label=library_label,
            strategy=strategy,
            label=label,
            description=description,
        )
        return fn
    return decorator


def register_chunker(name: str, label: str, description: str = ""):
    """Class decorator for chunker classes — registers on import.

    The class must be callable with no args to produce a chunker instance.
    Use it like::

        @register_chunker(name="docling_hybrid", label="Docling HybridChunker", ...)
        class DoclingHybridChunkerImpl:
            def chunk(self, markdown: str, params: dict) -> list[dict]: ...
    """
    def decorator(cls):
        registry.add_chunker(name=name, label=label, factory=cls, description=description)
        return cls
    return decorator


def register_converter(name: str, label: str, description: str = ""):
    """Class decorator for PDFConverter subclasses — registers on import.

    Apply to the converter class itself::

        @register_converter(
            name="pymupdf",
            label="PyMuPDF",
            description="Fast, lightweight. Best for standard digital PDFs.",
        )
        class PyMuPDFConverter(PDFConverter):
            ...
    """
    def decorator(cls):
        registry.add_converter(name=name, label=label, description=description)
        registry._converter_classes.setdefault(name, cls)
        return cls
    return decorator
