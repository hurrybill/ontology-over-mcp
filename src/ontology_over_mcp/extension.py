"""
Minimal Extension SPI (`OntologyExtension`) and Plugin Discovery (`ExtensionRegistry`)
for Ontology over MCP.

Designed with zero third-party runtime dependencies so core protocol/proxy validation
remains lightweight while optional extensions (such as `ontology_over_mcp.extensions.kg`
or third-party PyPI packages) can attach via `provider.use(...)`, `proxy-config.json`,
or standard Python entry points (`ontology_over_mcp.extensions`).
"""

from __future__ import annotations

import importlib
import importlib.metadata
import pathlib
from typing import Any

ENTRYPOINT_GROUP = "ontology_over_mcp.extensions"

_BUILTIN_EXTENSION_TARGETS: dict[str, str] = {
    "kg": "ontology_over_mcp.extensions.kg:KnowledgeGraphExtension",
}


class OntologyExtension:
    """Base contract for pluggable Ontology over MCP extension components."""

    name: str = ""
    extension_id: str = ""

    def capabilities(self) -> dict[str, Any]:
        """Return optional capability metadata merged under FastMCP `experimental_capabilities`."""
        return {}

    def on_attach(self, provider: Any) -> None:
        """Lifecycle hook invoked when attached to an `OntologyProvider` via `provider.use(...)`."""

    async def contribute_gate_triples(
        self,
        *,
        session: Any,
        tool_name: str,
        args: dict[str, Any],
        contract: Any,
    ) -> list[tuple[Any, Any, Any]]:
        """
        Optional async hook returning supplemental RDF triples to include in the
        ephemeral working graph for a single precondition check.

        Triples returned here are NEVER persisted into `session.abox` by core
        middleware; extensions must enforce their own epistemic trust boundaries.
        """
        return []

    @classmethod
    def validate_config(
        cls,
        config: dict[str, Any],
        base_dir: pathlib.Path,
        env_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Offline configuration validation hook invoked by `OntologyProxyConfig.validate_offline()`."""
        return {"status": "valid"}

    @classmethod
    def from_config(
        cls,
        config: dict[str, Any],
        base_dir: pathlib.Path,
        env_map: dict[str, str] | None = None,
    ) -> OntologyExtension:
        """Instantiate this extension from a declarative `proxy-config.json` `extensions.<name>` block."""
        raise NotImplementedError(
            f"Extension {cls.__name__} does not implement declarative `from_config(...)`."
        )


def _import_object(target: str) -> Any:
    if ":" not in target:
        raise ValueError(f"Invalid extension target {target!r}; expected 'module.path:ClassName'.")
    mod_name, attr_name = target.split(":", 1)
    mod = importlib.import_module(mod_name)
    obj = getattr(mod, attr_name)
    if not isinstance(obj, type) or not issubclass(obj, OntologyExtension):
        raise TypeError(f"Extension target {target!r} must be a subclass of OntologyExtension.")
    return obj


class ExtensionRegistry:
    """Registry resolving extensions from explicit registrations, built-ins, or entry points."""

    _explicit: dict[str, type[OntologyExtension]] = {}

    @classmethod
    def register(cls, name: str, extension_cls: type[OntologyExtension]) -> None:
        clean = name.strip()
        if not clean:
            raise ValueError("Extension name must be non-empty.")
        if not isinstance(extension_cls, type) or not issubclass(extension_cls, OntologyExtension):
            raise TypeError(f"{extension_cls!r} must be a subclass of OntologyExtension.")
        cls._explicit[clean] = extension_cls

    @classmethod
    def unregister(cls, name: str) -> None:
        cls._explicit.pop(name.strip(), None)

    @classmethod
    def _discover_entry_points(cls) -> dict[str, Any]:
        found: dict[str, Any] = {}
        try:
            eps = importlib.metadata.entry_points(group=ENTRYPOINT_GROUP)
            for ep in eps:
                found[ep.name] = ep
        except Exception:
            pass
        return found

    @classmethod
    def list_available(cls) -> list[str]:
        names = set(cls._explicit.keys())
        names.update(_BUILTIN_EXTENSION_TARGETS.keys())
        names.update(cls._discover_entry_points().keys())
        return sorted(names)

    @classmethod
    def resolve(cls, name: str) -> type[OntologyExtension]:
        clean = name.strip()
        if clean in cls._explicit:
            return cls._explicit[clean]

        eps = cls._discover_entry_points()
        if clean in eps:
            loaded = eps[clean].load()
            if not isinstance(loaded, type) or not issubclass(loaded, OntologyExtension):
                raise TypeError(
                    f"Entry point {clean!r} in group {ENTRYPOINT_GROUP!r} is not an OntologyExtension subclass."
                )
            return loaded

        if clean in _BUILTIN_EXTENSION_TARGETS:
            return _import_object(_BUILTIN_EXTENSION_TARGETS[clean])

        # Also support explicit `module.path:ClassName` specification for ad-hoc local plugins
        if ":" in clean:
            return _import_object(clean)

        raise KeyError(
            f"Unknown Ontology over MCP extension {clean!r}. Available: {cls.list_available()}"
        )
