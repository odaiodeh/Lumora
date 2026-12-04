"""Legacy ElementCardService simplified after M2 deletion of lumora.elements.cards."""

from collections import defaultdict
from typing import Any

from lumora.elements.catalog.element_registry import ElementRegistry
from lumora.elements.configuration.meta import ElementConfigMeta
from lumora.elements.domain.cards import Capability, ElementCard, Skill
from lumora.resources.secrets import redact_configuration_values


class ElementCardService:
    """Builds ElementCards in dependency order (removed at M4 Big Delete Gate)."""

    def __init__(self, element_registry: ElementRegistry):
        self._registry = element_registry

    def build_all_cards(self, configs: list[ElementConfigMeta]) -> dict[str, ElementCard]:
        config_map = {meta.rid: meta for meta in configs}
        deps = self._build_dependency_graph(configs)
        order = self._topological_sort(list(config_map.keys()), deps)

        cards: dict[str, ElementCard] = {}
        for rid in order:
            meta = config_map[rid]
            dep_cards = {
                dep_rid: cards[dep_rid] for dep_rid in deps.get(rid, []) if dep_rid in cards
            }
            cards[rid] = self._build_single_card(meta, dep_cards)
        return cards

    def build_single_card(
        self,
        config: ElementConfigMeta,
        dependency_cards: dict[str, ElementCard] | None = None,
    ) -> ElementCard:
        return self._build_single_card(config, dependency_cards or {})

    def _build_single_card(
        self,
        meta: ElementConfigMeta,
        dependency_cards: dict[str, ElementCard],
    ) -> ElementCard:
        spec = self._registry.get_spec(meta.category, meta.type_key)
        skills: list[Skill] = []
        capabilities: list[Capability] = []
        for dep_card in dependency_cards.values():
            skills.extend(dep_card.skills)
            capabilities.extend(dep_card.capabilities)
        for cap_name in getattr(spec, "capability_names", []):
            capabilities.append(Capability(name=cap_name))

        configuration: dict[str, Any] = {}
        system_message = getattr(meta.config, "system_message", None)
        if isinstance(system_message, str) and system_message.strip():
            configuration["system_message"] = system_message

        card = ElementCard(
            uid=meta.rid,
            category=spec.category,
            type_key=spec.type_key,
            name=meta.name,
            description=spec.description,
            skills=skills,
            capabilities=capabilities,
            configuration=configuration,
            metadata=None,
        )
        custom_builder = getattr(spec, "build_card", None)
        if callable(custom_builder):
            card = custom_builder(meta, card)

        content = {
            name: getattr(card, name)
            for name in (
                "name",
                "description",
                "skills",
                "capabilities",
                "configuration",
                "metadata",
            )
        }
        return card.model_copy(update=redact_configuration_values(meta.config, content))

    def _build_dependency_graph(self, configs: list[ElementConfigMeta]) -> dict[str, list[str]]:
        deps: dict[str, list[str]] = defaultdict(list)
        config_rids = {meta.rid for meta in configs}
        for meta in configs:
            for dep_rid in meta.dependency_rids:
                if dep_rid in config_rids:
                    deps[meta.rid].append(dep_rid)
        return dict(deps)

    def _topological_sort(self, rids: list[str], deps: dict[str, list[str]]) -> list[str]:
        visited: set[str] = set()
        order: list[str] = []

        def visit(rid: str) -> None:
            if rid in visited:
                return
            visited.add(rid)
            for dep_rid in deps.get(rid, []):
                visit(dep_rid)
            order.append(rid)

        for rid in rids:
            visit(rid)
        return order
