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

    // Native RE1 item IDs routed to the player's subweapon counters.
    constexpr int32_t DaggerItemId = 112;
    constexpr int32_t FlashGrenadeItemId = 113;
    constexpr int32_t BatteryPackItemId = 121;

    // Quantity counters relative to the player structure.
    constexpr uintptr_t DaggerQuantityOffset = 0x5088;
    constexpr uintptr_t CharacterSubweaponQuantityOffset = 0x508C;

    // Reads the player state byte.
    bool TryReadPlayerState(uint8_t& value, uintptr_t& address);

    // Reads the discovered menu flag: 0 = main menu, 1 = in game.
    bool TryReadMainMenuFlag(uint8_t& value, uintptr_t& address);

    // Writes the player state byte.
    bool TryWritePlayerState(uint8_t value, uintptr_t& address);

    // Adds quantity to a native subweapon counter. Returns false if the
    // player pointer, memory read/write, or read-back verification fails.
    bool TryAddSubweaponQuantity(int32_t itemId, uint32_t quantity);

    // Reads the player structure pointer from the game's global pointer.
    bool TryGetPlayerAddress(uintptr_t& playerAddress);
}
