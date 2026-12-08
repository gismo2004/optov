"""What every catalog-driven entity has in common.

One datapoint becomes one entity, and the platform only decides how it is presented. The
identity, device, category, icon, default enablement and the address attributes are the same
for a sensor, a number, a select and a switch, so they live here once.
"""

from typing import Any

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import async_generate_entity_id
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import OptolinkCoordinator
from .custom_entities import KEY_NAME, KEY_ON, is_on, onoff_unique_id


def add_with_stable_ids(
    hass: HomeAssistant,
    async_add_entities: AddConfigEntryEntitiesCallback,
    domain: str,
    entities: list[Any],
) -> None:
    """Add entities under their own suggested ids (`object_id_hint`).

    A stable entity id, so a reinstall lands on the same ids and keeps its history.
    """
    for entity in entities:
        entity.entity_id = async_generate_entity_id(
            f"{domain}.{{}}", entity.object_id_hint, hass=hass
        )
    async_add_entities(entities)


class OptolinkEntity(CoordinatorEntity[OptolinkCoordinator]):
    """One catalog datapoint of the controller."""

    _attr_has_entity_name = False
    # The description never changes and can run to a couple of thousand characters, so it
    # would be written to the database on every state change for no benefit at all.
    _unrecorded_attributes = frozenset({"description"})

    def __init__(
        self,
        coordinator: OptolinkCoordinator,
        definition: dict[str, Any],
    ) -> None:
        super().__init__(coordinator)
        self._def = definition
        self._attr_name = definition["name"]
        self._attr_unique_id = f"{coordinator.stable_id}_{definition['id']}"
        self._attr_device_info = (
            coordinator.get_unlisted_device_info()
            if definition.get("unlisted")
            else coordinator.get_device_info(definition.get("circuit"))
        )
        self._attr_entity_category = definition.get("entity_category")
        self._attr_icon = definition.get("icon")
        self._attr_entity_registry_enabled_default = definition.get(
            "enabled_by_default", True
        )

    @property
    def object_id_hint(self) -> str:
        """The entity id to suggest: built from the model, not the device's display name.

        Home Assistant composes an entity id from the device name at creation and never
        revisits it, so ids would otherwise depend on what the device happened to be called
        at the time. The model code is stable, which is what lets a reinstall land on the same
        ids and keep its history. See profiles.stable_object_id.
        """
        return self.coordinator.object_id(self._def.get("circuit"), self._attr_name)

    @property
    def raw_value(self) -> Any:
        """The decoded value the last poll produced for this datapoint, or None."""
        return (self.coordinator.data or {}).get(self._def["id"])

    @property
    def available(self) -> bool:
        """Unavailable until the datapoint has been read once, as well as whenever polling fails.

        Before the first read there is nothing to show. Reported as unknown instead, a switch
        is drawn with separate on and off buttons and its on icon, which reads like a state
        rather than the absence of one.
        """
        return super().available and self._def["id"] in (self.coordinator.data or {})

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Where the value came from, and what the controller says it means.

        The description is the catalog's own text for the datapoint. A coding parameter's
        name tells you what it is called; only this tells you what changing it will do, and
        for the settings that matter -- changeover thresholds, hysteresis, temperature
        limits -- that is the difference between an informed change and a guess.
        """
        attrs: dict[str, Any] = {
            "address": f"0x{self._def['address']:04X}",
            "bytes": self._def["bytes"],
        }
        if description := self._def.get("description"):
            attrs["description"] = description
        if (default := self._def.get("catalog_default")) is not None:
            attrs["catalog_default"] = self._as_state(default)
        return attrs

    def _as_state(self, raw: float) -> Any:
        """A raw catalog value the way this entity's state shows it: an option by its name."""
        return self._def.get("options", {}).get(raw, raw)


def place_as_custom(
    entity: OptolinkEntity, coordinator: OptolinkCoordinator, custom: dict[str, Any]
) -> None:
    """Give a reading the user made writable its own identity: the same value under its own
    unique id, on the device that holds the custom entities."""
    entity._attr_unique_id = custom["unique_id"]
    entity._attr_name = custom[KEY_NAME]
    entity._attr_device_info = coordinator.get_custom_device_info()
    # The user asked for this one, so it is shown regardless of the source's tier.
    entity._attr_entity_registry_enabled_default = True
    entity._attr_entity_category = None


class OptolinkOnOffEntity(OptolinkEntity):
    """An on/off entity the user added for a two-state datapoint (custom_entities.py), or the
    switch of a reading they made writable.

    "On" is the raw value the user chose. It shows the datapoint's value under its own unique
    id, on the device that holds the custom entities rather than among the values.
    """

    def __init__(
        self, coordinator: OptolinkCoordinator, entity: dict[str, Any]
    ) -> None:
        super().__init__(coordinator, entity["item"])
        self._on_value = int(entity[KEY_ON])
        # A writable entity brings its own id, so it can sit next to an on/off entity of the
        # same value.
        self._attr_unique_id = entity.get("unique_id") or onoff_unique_id(
            coordinator.stable_id, self._def["id"]
        )
        self._attr_name = entity[KEY_NAME]
        self._attr_device_info = coordinator.get_custom_device_info()
        # The user asked for this one, so it is shown regardless of the source's tier.
        self._attr_entity_registry_enabled_default = True
        self._attr_entity_category = None

    @property
    def is_on(self) -> bool | None:
        return is_on(self.raw_value, self._def, self._on_value)

    def _as_state(self, raw: float) -> str:
        return STATE_ON if raw == self._on_value else STATE_OFF
