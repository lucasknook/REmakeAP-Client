"""Load and classify Resident Evil 1 Remake location definitions."""

import json
import logging
from pathlib import Path

logger = logging.getLogger("Client")

# APWorld data is copied into the client repository under data/.
LOCATION_DATA_DIR = Path(__file__).resolve().parent / "data"
_location_definitions = {}


def LoadLocationDefinitions(character: str, difficulty: str):
    """
    Load physical location definitions from the APWorld data tree.

    Standard locations are always loaded. Hardcore-only locations are added
    for Hardcore slots, matching the APWorld's separate location file.
    The returned dictionary is indexed by the game's raw Group 3 game_flag.
    """
    character = str(character).strip().lower()
    difficulty = str(difficulty).strip().lower()
    cache_key = (character, difficulty)

    if cache_key in _location_definitions:
        return _location_definitions[cache_key]

    if character not in {"chris", "jill"}:
        logger.warning("Cannot load location data: unsupported character %r.", character)
        return None

    location_files = [LOCATION_DATA_DIR / character / "locations.json"]
    if difficulty == "hardcore":
        location_files.append(
            LOCATION_DATA_DIR / character / "locations_hardcore.json"
        )

    locations_by_flag = {}

    for path in location_files:
        try:
            with path.open("r", encoding="utf-8") as file:
                data = json.load(file)
        except FileNotFoundError:
            # Hardcore location files may legitimately be absent/empty for a
            # character, but the standard file is required.
            if path.name == "locations_hardcore.json":
                continue
            logger.error("Cannot load location data: file not found at %s.", path)
            return None
        except (OSError, json.JSONDecodeError) as error:
            logger.error("Could not load location data from %s: %s", path, error)
            return None

        if not isinstance(data, list):
            logger.error("Invalid location data at %s: expected a JSON list.", path)
            return None

        for location in data:
            if not isinstance(location, dict):
                continue

            raw_flag = location.get("game_flag")
            if raw_flag is None or str(raw_flag).lower() == "undefined":
                continue

            try:
                game_flag = int(raw_flag)
            except (TypeError, ValueError):
                logger.warning(
                    "Skipping location with invalid game_flag %r in %s.",
                    raw_flag,
                    path.name,
                )
                continue

            if not 0 <= game_flag < 512:
                logger.warning(
                    "Skipping location with out-of-range game_flag %s in %s.",
                    game_flag,
                    path.name,
                )
                continue

            if game_flag in locations_by_flag:
                logger.error(
                    "Duplicate game_flag %s in APWorld location data for %s; "
                    "refusing ambiguous lookup.",
                    game_flag,
                    character,
                )
                return None

            locations_by_flag[game_flag] = location

    _location_definitions[cache_key] = locations_by_flag
    logger.debug(
        "Loaded %s %s location definition(s) for %s difficulty.",
        len(locations_by_flag),
        character,
        difficulty or "normal",
    )
    return locations_by_flag


def IsLocationRandomized(game_flag: int, character: str, difficulty: str):
    """
    Return True/False for a known location, or None if it cannot be classified.

    As in RE2R, randomized=0 is vanilla unless force_item is set. Missing
    randomized values default to randomized.
    """
    locations = LoadLocationDefinitions(character, difficulty)
    if locations is None:
        return None

    location = locations.get(int(game_flag))
    if location is None:
        return None

    return (
        location.get("randomized", 1) != 0
        or bool(location.get("force_item"))
    )


