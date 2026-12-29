"""APWorld item-definition loading and ID lookup helpers."""

import json
import logging
from pathlib import Path

logger = logging.getLogger("Client")

# APWorld data is copied into the client repository under data/.
DATA_DIR = Path(__file__).resolve().parent / "data"
ITEMS_JSON_PATH = DATA_DIR / "items.json"
_item_definitions = None


def ConvertAPItemID(ap_item_id: int) -> int:
    return ap_item_id % 1000


def LoadItemDefinitions():
    """Load the APWorld item definitions from data/items.json."""
    global _item_definitions

    if _item_definitions is not None:
        return _item_definitions

    try:
        with ITEMS_JSON_PATH.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        logger.error(
            "Cannot process received items: %s was not found beside client.py.",
            ITEMS_JSON_PATH.name,
        )
        return None
    except (OSError, json.JSONDecodeError) as error:
        logger.error("Could not load item definitions from %s: %s", ITEMS_JSON_PATH, error)
        return None

    if not isinstance(data, list):
        logger.error("Invalid item data at %s: expected a JSON list.", ITEMS_JSON_PATH)
        return None

    _item_definitions = data
    logger.debug("Loaded %s item definitions from %s.", len(_item_definitions), ITEMS_JSON_PATH)
    return _item_definitions


def FindItemDefinitionByNativeID(native_item_id: int):
    """Find an ordinary RE1 item by its decimal in-game ID."""
    definitions = LoadItemDefinitions()
    if definitions is None:
        return None

    for item_data in definitions:
        decimal_id = item_data.get("decimal")
        if decimal_id is None:
            continue

        try:
            if int(str(decimal_id), 10) == native_item_id:
                return item_data
        except (TypeError, ValueError):
            logger.warning(
                "Skipping invalid decimal ID in %s for %s.",
                ITEMS_JSON_PATH.name,
                item_data.get("name", "unnamed item"),
            )

    return None


def FindSpecialItemByAPID(ap_item_id: int):
    """
    Find entries without a native decimal ID, such as Victory.
    Normalize the character offset just as we do for ordinary item IDs.
    These items are recognized but must not be sent to the native Item Box.
    """
    definitions = LoadItemDefinitions()
    if definitions is None:
        return None

    normalized_ap_item_id = ConvertAPItemID(ap_item_id)

    for item_data in definitions:
        if item_data.get("decimal") is not None:
            continue

        try:
            if int(item_data.get("id")) == normalized_ap_item_id:
                return item_data
        except (TypeError, ValueError):
            continue

    return None
