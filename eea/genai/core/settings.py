"""Registry-backed settings helpers for `eea.genai.*` packages."""

from __future__ import annotations

from functools import lru_cache
import logging
import os

from plone.registry.interfaces import IRegistry
from zope.component import getUtilitiesFor, queryUtility
from zope.interface.interface import InterfaceClass
from zope.schema import getFieldNames

from eea.genai.core.interfaces import (
    IAgentConfiguration,
    IGenAISettings,
    IGenAISettingsSection,
)

logger = logging.getLogger("eea.genai.core")

GENAI_SETTINGS_PREFIX = IGenAISettings.__identifier__


def get_settings_value(schema, name):
    """Read a contributed setting, using its schema default before installation."""
    registry = queryUtility(IRegistry)
    if registry is None:
        return schema[name].default
    value = registry.get(f"{GENAI_SETTINGS_PREFIX}.{name}", None)
    return schema[name].default if value is None else value


@lru_cache(maxsize=32)
def _combined_schema(schemas):
    names = set()
    for schema in schemas:
        fields = set(getFieldNames(schema))
        duplicates = names & fields
        if duplicates:
            raise ValueError(f"Duplicate GenAI settings fields: {sorted(duplicates)}")
        names.update(fields)
    return InterfaceClass(
        "IGenAIControlpanelSettings", bases=schemas, __module__=__name__
    )


def get_controlpanel_schema():
    """Compose the core and installed package schemas without changing registry keys.

    A package can be imported while its ``default`` profile was never applied;
    composing such a section makes ``registry.forInterface`` fail on the
    missing record, so it is skipped until the profile is installed.
    """
    registry = queryUtility(IRegistry)
    schemas = [IGenAISettings]
    for name, section in sorted(getUtilitiesFor(IGenAISettingsSection)):
        fields = getFieldNames(section.schema)
        if registry is None or all(
            f"{GENAI_SETTINGS_PREFIX}.{field}" in registry.records
            for field in fields
        ):
            schemas.append(section.schema)
        else:
            logger.warning(
                "Skipping GenAI settings section %r: its registry records are "
                "not installed (install the package profile first)",
                name,
            )
    return _combined_schema(tuple(schemas))


def get_public_settings():
    """Expose only the master switch and explicit package feature payloads."""
    return {
        "enabled": is_enabled(),
        "features": {
            name: section.get_public_settings()
            for name, section in sorted(getUtilitiesFor(IGenAISettingsSection))
        },
    }


def get_llm_provider(default: str = "openai-compatible") -> str:
    """Return provider from registry, falling back to default."""
    settings = _get_registry_settings()
    if settings is None:
        return default
    return getattr(settings, "llm_provider", default) or default


def get_llm_model() -> str:
    """Return model name from registry, falling back to LLM_MODEL env var."""
    settings = _get_registry_settings()
    value = ""
    if settings is not None:
        value = (getattr(settings, "llm_model", "") or "").strip()
    return value or os.environ.get("LLM_MODEL", "")


def get_llm_api_url() -> str:
    """Return API URL from registry, falling back to LLM_URL env var."""
    settings = _get_registry_settings()
    value = ""
    if settings is not None:
        value = (getattr(settings, "llm_api_url", "") or "").strip()
    return value or os.environ.get("LLM_URL", "")


def is_enabled(default: bool = True) -> bool:
    settings = _get_registry_settings()
    if settings is None:
        return default
    return bool(getattr(settings, "enabled", default))


def get_global_system_rules() -> str:
    settings = _get_registry_settings()
    if settings is None:
        return ""
    return (getattr(settings, "global_system_rules", "") or "").strip()


def get_mcp_servers_config() -> dict:
    """Return parsed mcp_servers_json from registry."""
    settings = _get_registry_settings()
    if settings is None:
        return {}
    mcp_servers = getattr(settings, "mcp_servers_json", {})
    if not mcp_servers:
        return {}
    return mcp_servers if isinstance(mcp_servers, dict) else {}


def get_agents_config() -> list[dict]:
    """Return agents configuration, merging ZCML defaults with registry overrides.

    ZCML-registered agents (via <genai:agent>) provide defaults.
    Registry agents_json overrides agents with the same name.
    """
    # Start with ZCML defaults
    by_name = _get_zcml_agents()

    # Override with registry-configured agents
    for agent in _get_registry_agents():
        if isinstance(agent, dict) and agent.get("name"):
            by_name[agent["name"]] = agent

    return list(by_name.values())


def get_agent_config(agent_name: str) -> dict | None:
    """Return a specific agent config by name, or None if not found.

    Checks registry first (overrides), then falls back to ZCML defaults.
    """
    # Check registry overrides first
    for agent in _get_registry_agents():
        if isinstance(agent, dict) and agent.get("name") == agent_name:
            return agent

    # Fall back to ZCML defaults
    zcml_agents = _get_zcml_agents()
    return zcml_agents.get(agent_name)


def validate_agent_config(config: dict) -> list[str]:
    """Return a list of validation errors for an agent config dict.

    Checks that:
      - the tools, enrichers (skills/context_providers), and mcp_servers
        named in the config are registered in the ZCA registry.
      - max_iterations is positive when present.
      - output_type, if set, can be imported.

    Empty list means valid. Intended for use at config-load time so a
    typo in agents_json (control panel JSON) fails fast rather than at
    first agent invocation.
    """
    from importlib import import_module

    from eea.genai.core.interfaces import IAgentTool, IEnricher
    from eea.genai.core.mcp import parse_tool_refs

    errors: list[str] = []
    name = config.get("name") or "<unnamed>"

    tools = config.get("tools") or []
    zca_tools, _mcp_refs = parse_tool_refs(tools)
    registered_tools = {n for n, _ in getUtilitiesFor(IAgentTool)}
    for t in zca_tools:
        if t not in registered_tools:
            errors.append(f"Agent '{name}': unknown tool '{t}'")

    enricher_names: list[str] = []
    for key in ("enrichers", "skills", "context_providers"):
        for n in config.get(key) or []:
            if n not in enricher_names:
                enricher_names.append(n)
    registered_enrichers = {n for n, _ in getUtilitiesFor(IEnricher)}
    for e in enricher_names:
        if e not in registered_enrichers:
            errors.append(f"Agent '{name}': unknown enricher '{e}'")

    mcp_servers = config.get("mcp_servers") or []
    if mcp_servers:
        mcp_config = get_mcp_servers_config()
        for server in mcp_servers:
            if server not in mcp_config:
                errors.append(f"Agent '{name}': unknown mcp_server '{server}'")

    max_iter = config.get("max_iterations")
    if max_iter is not None and (not isinstance(max_iter, int) or max_iter < 1):
        errors.append(
            f"Agent '{name}': max_iterations must be positive int, got {max_iter!r}"
        )

    output_type = config.get("output_type")
    if output_type:
        if "." not in output_type:
            errors.append(
                f"Agent '{name}': output_type must be a dotted path "
                f"(module.Class), got '{output_type}'"
            )
        else:
            module_path, attr = output_type.rsplit(".", 1)
            try:
                getattr(import_module(module_path), attr)
            except (ImportError, AttributeError) as exc:
                errors.append(
                    f"Agent '{name}': output_type '{output_type}' cannot be "
                    f"imported: {exc}"
                )

    return errors


def get_agent_for_content_type(agent_name: str, content_type: str) -> str | None:
    """Return the resolved agent name for a content type.

    Tries ``agent_name:content_type`` first (e.g. ``summarizer:EEAFigure``).
    Falls back to ``agent_name`` if no content-type-specific agent exists.
    Returns None if neither is registered.
    """
    specific = f"{agent_name}:{content_type}"
    if get_agent_config(specific) is not None:
        return specific
    if get_agent_config(agent_name) is not None:
        return agent_name
    return None


def _get_registry_settings():
    registry = queryUtility(IRegistry)
    if registry is None:
        return None
    try:
        return registry.forInterface(IGenAISettings, check=False)
    except Exception:
        # Registry records may not exist if profile wasn't installed yet.
        return None


def _get_zcml_agents() -> dict[str, dict]:
    """Collect default agent configs registered via <genai:agent> ZCML directive."""
    agents = {}
    for name, util in getUtilitiesFor(IAgentConfiguration):
        agents[name] = util.config
    return agents


def _get_registry_agents() -> list[dict]:
    """Parse agents_json from the registry."""
    settings = _get_registry_settings()
    if settings is None:
        return []
    agents = getattr(settings, "agents_json", [])
    if not agents:
        return []
    return agents if isinstance(agents, list) else []
