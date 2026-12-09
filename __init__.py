"""The Beckhoff ADS integration."""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import pyads
import voluptuous as vol
import yaml
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.reload import async_setup_reload_service
from homeassistant.util import slugify

from .const import (
    CONF_ADSTYPE,
    CONF_ADSVAR,
    CONF_AMS_NET_ID,
    CONF_CONTROLLER,
    CONF_CONTROLLERS,
    CONF_DEFAULT_ENTITY_ID,
    CONF_DIVISOR,
    CONF_ENTITIES,
    CONF_HOST,
    CONF_PORT,
    DOMAIN,
    ENTITY_TYPES,
    LEGACY_ADS_DOMAIN,
    LEGACY_ADS_TYPES,
    RECONNECT_BACKOFF_FACTOR,
    RECONNECT_INITIAL_DELAY,
    RECONNECT_MAX_DELAY,
    SERVICE_FORCE_RECONNECT,
    SERVICE_WRITE_DATA_BY_NAME,
    YAML_CONFIG_FILE,
)
from .entity import build_unique_id
from .hub import BeckhoffADSHub

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

DATA_LEGACY_ADS_ACTIVE = f"{DOMAIN}_legacy_ads_active"

PLC_TYPES: dict[str, Any] = {
    "BOOL": pyads.PLCTYPE_BOOL,
    "BYTE": pyads.PLCTYPE_BYTE,
    "SINT": pyads.PLCTYPE_SINT,
    "USINT": pyads.PLCTYPE_USINT,
    "INT": pyads.PLCTYPE_INT,
    "UINT": pyads.PLCTYPE_UINT,
    "WORD": pyads.PLCTYPE_WORD,
    "DINT": pyads.PLCTYPE_DINT,
    "UDINT": pyads.PLCTYPE_UDINT,
    "DWORD": pyads.PLCTYPE_DWORD,
    "REAL": pyads.PLCTYPE_REAL,
    "LREAL": pyads.PLCTYPE_LREAL,
    "STRING": pyads.PLCTYPE_STRING,
    "TIME": pyads.PLCTYPE_TIME,
    "DATE": pyads.PLCTYPE_DATE,
    "DT": pyads.PLCTYPE_DT,
    "TOD": pyads.PLCTYPE_TOD,
}


def normalize_plc_type(value: Any) -> str:
    """Accept legacy lowercase ADS types (e.g. 'int') and PLC type names."""
    name = str(value).strip()
    return LEGACY_ADS_TYPES.get(name.lower(), name.upper())


def _normalize_entity_config(config: Any) -> Any:
    """Translate legacy 'ads' platform keys to this integration's keys.

    Entries using 'adsvar' keep the legacy semantics: sensors default to INT
    and 'factor' divides the raw value.
    """
    if not isinstance(config, dict):
        return config
    config = dict(config)

    platform = config.pop("platform", None)
    if platform not in (None, LEGACY_ADS_DOMAIN, DOMAIN):
        raise vol.Invalid(f"Unsupported platform '{platform}'")

    if CONF_ADSVAR in config:
        if "plc_address" in config:
            raise vol.Invalid("Use either 'adsvar' or 'plc_address', not both")
        config["plc_address"] = config.pop(CONF_ADSVAR)
        # Same entity ID the legacy integration would generate from the name
        if (
            CONF_DEFAULT_ENTITY_ID not in config
            and config.get("type") in ENTITY_TYPES
            and isinstance(config.get("name"), str)
            and (object_id := slugify(config["name"]))
        ):
            config[CONF_DEFAULT_ENTITY_ID] = f"{config['type']}.{object_id}"
        if CONF_ADSTYPE not in config and "plc_type" not in config:
            if config.get("type") == "sensor":
                config["plc_type"] = "INT"
        if "factor" in config:
            config[CONF_DIVISOR] = config.pop("factor")

    if CONF_ADSTYPE in config:
        if "plc_type" in config:
            raise vol.Invalid("Use either 'adstype' or 'plc_type', not both")
        config["plc_type"] = config.pop(CONF_ADSTYPE)

    if "plc_type" in config:
        config["plc_type"] = normalize_plc_type(config["plc_type"])

    if CONF_DEFAULT_ENTITY_ID in config:
        entity_id = cv.entity_id(config[CONF_DEFAULT_ENTITY_ID])
        if entity_id.split(".", 1)[0] != config.get("type"):
            raise vol.Invalid(
                f"'{CONF_DEFAULT_ENTITY_ID}' {entity_id} does not match "
                f"type '{config.get('type')}'"
            )
        config[CONF_DEFAULT_ENTITY_ID] = entity_id

    return config


# YAML Schema for entities
ENTITY_SCHEMA = vol.Schema({
    vol.Required("name"): cv.string,
    vol.Required("type"): vol.In(ENTITY_TYPES),
    vol.Required("plc_address"): cv.string,
    vol.Optional(CONF_CONTROLLER): cv.string,
    vol.Optional(CONF_DEFAULT_ENTITY_ID): cv.entity_id,
    vol.Optional("unit_of_measurement"): cv.string,
    vol.Optional("device_class"): cv.string,
    vol.Optional("state_class"): cv.string,
    vol.Optional("icon"): cv.string,
    vol.Optional("options", default=[]): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("scan_interval", default=5): cv.positive_int,
    vol.Optional("use_notifications", default=True): cv.boolean,
    vol.Optional("plc_type", default="REAL"): cv.string,  # For sensors/numbers
    vol.Optional("factor", default=1.0): vol.Coerce(float),  # Scaling factor
    vol.Optional(CONF_DIVISOR): vol.All(
        vol.Coerce(float), vol.Range(min=0, min_included=False)
    ),
    vol.Optional("offset", default=0.0): vol.Coerce(float),  # Offset
    vol.Optional("precision", default=None): vol.Any(None, vol.Coerce(int)),  # Decimal places
    # Number-specific options
    vol.Optional("min_value", default=0): vol.Coerce(float),  # Minimum value
    vol.Optional("max_value", default=100): vol.Coerce(float),  # Maximum value
    vol.Optional("step", default=1): vol.Coerce(float),  # Step size
    vol.Optional("mode", default="slider"): vol.In(["slider", "box"]),  # UI mode
})


ENTITY_LISTS_SCHEMA = {
    vol.Optional(CONF_ENTITIES, default=[]): vol.All(cv.ensure_list, [dict]),
    **{
        vol.Optional(entity_type): vol.All(cv.ensure_list, [dict])
        for entity_type in ENTITY_TYPES
    },
}


def _collect_entities(
    config: dict[str, Any], controller: str | None = None
) -> list[dict[str, Any]]:
    """Return the entities list plus legacy style per-platform lists."""
    entities = list(config.get(CONF_ENTITIES, []))
    for entity_type in ENTITY_TYPES:
        for item in config.get(entity_type, []):
            if item.get("type", entity_type) != entity_type:
                raise vol.Invalid(
                    f"Entity '{item.get('name')}' in '{entity_type}' has "
                    f"type '{item['type']}'"
                )
            entities.append({**item, "type": entity_type})
    if controller is None:
        return entities
    for item in entities:
        if item.get(CONF_CONTROLLER, controller) != controller:
            raise vol.Invalid(
                f"Entity '{item.get('name')}' in controller group '{controller}' "
                f"has controller '{item[CONF_CONTROLLER]}'"
            )
    return [{**item, CONF_CONTROLLER: controller} for item in entities]


def _merge_platform_lists(config: dict[str, Any]) -> dict[str, Any]:
    """Merge per-platform lists and controller groups into one list."""
    entities = _collect_entities(config)
    for group in config.get(CONF_CONTROLLERS, []):
        entities.extend(_collect_entities(group, group[CONF_CONTROLLER]))
    return {CONF_ENTITIES: entities}


DOMAIN_CONFIG_SCHEMA = vol.All(
    vol.Schema({
        **ENTITY_LISTS_SCHEMA,
        vol.Optional(CONF_CONTROLLERS, default=[]): [
            vol.Schema({
                vol.Required(CONF_CONTROLLER): cv.string,
                **ENTITY_LISTS_SCHEMA,
            })
        ],
    }),
    _merge_platform_lists,
    vol.Schema({
        vol.Required(CONF_ENTITIES): [
            vol.All(_normalize_entity_config, ENTITY_SCHEMA)
        ],
    }),
)

CONFIG_SCHEMA = vol.Schema(
    {DOMAIN: DOMAIN_CONFIG_SCHEMA}, extra=vol.ALLOW_EXTRA
)


def _validate_write_data(data: dict[str, Any]) -> dict[str, Any]:
    """Validate and convert the value for the requested PLC type."""
    data = dict(data)
    type_name = normalize_plc_type(data[CONF_ADSTYPE])
    if type_name not in PLC_TYPES:
        raise vol.Invalid(f"Unsupported adstype '{data[CONF_ADSTYPE]}'")
    data[CONF_ADSTYPE] = type_name

    value = data["value"]
    if type_name == "BOOL":
        data["value"] = cv.boolean(value)
    elif type_name in ("REAL", "LREAL"):
        data["value"] = vol.Coerce(float)(value)
    elif type_name == "STRING":
        data["value"] = cv.string(value)
    else:
        data["value"] = vol.Coerce(int)(value)
    return data


SCHEMA_SERVICE_WRITE_DATA_BY_NAME = vol.All(
    vol.Schema({
        vol.Optional(CONF_CONTROLLER): cv.string,
        vol.Required(CONF_ADSVAR): cv.string,
        vol.Required(CONF_ADSTYPE): cv.string,
        vol.Required("value"): vol.Any(int, float, bool, str),
    }),
    _validate_write_data,
)


def _get_target_hub(hass: HomeAssistant, controller: str | None) -> BeckhoffADSHub:
    """Return the loaded hub for the requested controller (AMS Net ID)."""
    hubs = [
        hub
        for hub in hass.data.get(DOMAIN, {}).values()
        if isinstance(hub, BeckhoffADSHub)
    ]
    if controller is not None:
        hubs = [hub for hub in hubs if hub.ams_net_id == controller]
        if not hubs:
            raise ServiceValidationError(
                f"No loaded Beckhoff ADS controller with AMS Net ID '{controller}'"
            )
    elif len(hubs) > 1:
        raise ServiceValidationError(
            "Multiple Beckhoff ADS controllers are configured; "
            "set 'controller' to the target AMS Net ID"
        )
    if not hubs:
        raise ServiceValidationError("No Beckhoff ADS controller is loaded")
    if len(hubs) > 1:
        raise ServiceValidationError(
            f"AMS Net ID '{controller}' matches multiple controllers"
        )
    return hubs[0]


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up the Beckhoff ADS integration."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DATA_LEGACY_ADS_ACTIVE] = LEGACY_ADS_DOMAIN in config
    
    # Register the built-in reload service for platforms
    await async_setup_reload_service(hass, DOMAIN, PLATFORMS)
    
    # Register custom reload service for YAML configuration
    async def reload_yaml_config(call: ServiceCall) -> None:
        """Reload YAML configuration."""
        # Reload all config entries for this domain
        for entry in hass.config_entries.async_entries(DOMAIN):
            await hass.config_entries.async_reload(entry.entry_id)
    
    hass.services.async_register(DOMAIN, "reload_yaml", reload_yaml_config)

    async def write_data_by_name(call: ServiceCall) -> None:
        """Write a value to a PLC variable (compatible with ads.write_data_by_name)."""
        hub = _get_target_hub(hass, call.data.get(CONF_CONTROLLER))
        ads_var = call.data[CONF_ADSVAR]
        type_name = call.data[CONF_ADSTYPE]
        try:
            await hub.async_write_value(
                ads_var, call.data["value"], PLC_TYPES[type_name]
            )
        except Exception as err:  # hub raises generic exceptions
            raise HomeAssistantError(
                f"Failed to write {ads_var} on {hub.ams_net_id}: {err}"
            ) from err

    hass.services.async_register(
        DOMAIN,
        SERVICE_WRITE_DATA_BY_NAME,
        write_data_by_name,
        schema=SCHEMA_SERVICE_WRITE_DATA_BY_NAME,
    )

    async def force_reconnect(call: ServiceCall) -> None:
        """Reconnect one controller, or all controllers if none is given."""
        controller = call.data.get(CONF_CONTROLLER)
        if controller is None:
            hubs = [
                hub
                for hub in hass.data.get(DOMAIN, {}).values()
                if isinstance(hub, BeckhoffADSHub)
            ]
        else:
            hubs = [_get_target_hub(hass, controller)]
        for hub in hubs:
            await hub.async_force_reconnect()

    hass.services.async_register(
        DOMAIN,
        SERVICE_FORCE_RECONNECT,
        force_reconnect,
        schema=vol.Schema({vol.Optional(CONF_CONTROLLER): cv.string}),
    )
    
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Beckhoff ADS from a config entry."""
    host = entry.data[CONF_HOST]
    port = entry.data[CONF_PORT]
    ams_net_id = entry.data[CONF_AMS_NET_ID]
    
    # Load YAML configuration
    yaml_config = await _load_yaml_config(hass)
    entities_config = _get_controller_entities_config(
        hass, entry, yaml_config.get(CONF_ENTITIES, [])
    )
    entities_config = _async_migrate_legacy_entities(hass, entry, entities_config)
    
    # Create and setup hub
    hub = BeckhoffADSHub(hass, host, port, ams_net_id, entities_config)
    
    try:
        await hub.async_setup()
    except Exception as err:
        _LOGGER.error("Failed to setup Beckhoff ADS hub: %s", err)
        raise ConfigEntryNotReady from err
    
    hass.data[DOMAIN][entry.entry_id] = hub
    
    # Setup platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    
    if unload_ok:
        hub: BeckhoffADSHub = hass.data[DOMAIN].pop(entry.entry_id)
        await hub.async_close()
    
    return unload_ok


@callback
def _async_migrate_legacy_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entities_config: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Take over entity registry entries of the legacy 'ads' integration.

    The legacy integration used the ADS variable as unique ID. Moving the
    registry entry keeps entity ID, name, area, customizations and history.
    Entities whose legacy counterpart is still loaded are skipped, so no
    duplicate '_2' entity IDs are created while both integrations run.
    """
    ent_reg = er.async_get(hass)
    host = entry.data[CONF_HOST]
    ams_net_id = entry.data[CONF_AMS_NET_ID]
    legacy_active = hass.data.get(DATA_LEGACY_ADS_ACTIVE, False)
    result: list[dict[str, Any]] = []
    skipped = 0

    for config in entities_config:
        plc_address = config["plc_address"]
        platform = config["type"]
        legacy_entity_id = ent_reg.async_get_entity_id(
            platform, LEGACY_ADS_DOMAIN, plc_address
        )
        new_unique_id = build_unique_id(host, ams_net_id, plc_address)

        if legacy_entity_id is None or ent_reg.async_get_entity_id(
            platform, DOMAIN, new_unique_id
        ):
            result.append(config)
            continue

        if legacy_active:
            skipped += 1
            continue

        try:
            ent_reg.async_update_entity_platform(
                legacy_entity_id,
                DOMAIN,
                new_config_entry_id=entry.entry_id,
                new_unique_id=new_unique_id,
            )
        except ValueError as err:
            _LOGGER.warning(
                "Skipping %s: legacy ADS entity %s could not be taken over (%s). "
                "Remove the legacy 'ads' configuration and restart Home Assistant",
                plc_address,
                legacy_entity_id,
                err,
            )
            continue

        _LOGGER.info(
            "Migrated legacy ADS entity %s to %s", legacy_entity_id, DOMAIN
        )
        result.append(config)

    if skipped:
        _LOGGER.warning(
            "Skipping %d entities that still belong to the legacy 'ads' "
            "integration. Remove 'ads:' and its platform entries from "
            "configuration.yaml and restart to migrate them with their entity IDs",
            skipped,
        )

    return result


def _get_controller_entities_config(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entities_config: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return entities assigned to this controller.

    Controller is the AMS Net ID configured for the matching config entry.
    Unassigned legacy entities remain supported for a single-controller setup.
    """
    controller = entry.data[CONF_AMS_NET_ID]
    configured_controllers = hass.config_entries.async_entries(DOMAIN)

    if len(configured_controllers) == 1:
        return [
            config
            for config in entities_config
            if config.get(CONF_CONTROLLER) in (None, controller)
        ]

    unassigned_entities = [
        config for config in entities_config if CONF_CONTROLLER not in config
    ]
    if unassigned_entities:
        _LOGGER.warning(
            "Ignoring %d unassigned Beckhoff ADS entities because multiple "
            "controllers are configured. Set 'controller' to the controller's "
            "AMS Net ID for each entity.",
            len(unassigned_entities),
        )

    return [
        config
        for config in entities_config
        if config.get(CONF_CONTROLLER) == controller
    ]


async def _load_yaml_config(hass: HomeAssistant) -> dict[str, Any]:
    """Load configuration from YAML file."""
    config_path = hass.config.path(YAML_CONFIG_FILE)
    
    if not os.path.isfile(config_path):
        _LOGGER.debug("YAML config file not found: %s", config_path)
        return {}
    
    try:
        # Use async file reading to avoid blocking
        def read_yaml_file():
            with open(config_path, encoding="utf-8") as file:
                return yaml.safe_load(file) or {}
        
        config = await hass.async_add_executor_job(read_yaml_file)
            
        # Validate configuration
        if DOMAIN in config:
            config[DOMAIN] = CONFIG_SCHEMA({DOMAIN: config[DOMAIN]})[DOMAIN]
            return config[DOMAIN]
            
    except Exception as err:
        _LOGGER.error("Error loading YAML config: %s", err)
    
    return {}