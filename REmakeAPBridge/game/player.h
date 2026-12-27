#pragma once

#include <Windows.h>
#include <cstdint>
#include <cstddef>

namespace Player {
    // Address of the global pointer to the player structure.
    constexpr uintptr_t PlayerPointerAddress = 0x00CF2F28;

    // Offsets relative to the player structure.
    constexpr uintptr_t PlayerStateOffset = 0x2D;
    constexpr uintptr_t MainMenuFlagOffset = 0xE477D;

    // Reads the player state byte.
    bool TryReadPlayerState(uint8_t& value, uintptr_t& address);

    // Reads the discovered menu flag: 0 = main menu, 1 = in game.
    bool TryReadMainMenuFlag(uint8_t& value, uintptr_t& address);

    // Writes the player state byte.
    bool TryWritePlayerState(uint8_t value, uintptr_t& address);

    // Reads the player structure pointer from the game's global pointer.
    bool TryGetPlayerAddress(uintptr_t& playerAddress);
}
