#pragma once

#include <Windows.h>
#include <cstddef>
#include <cstdint>

namespace Box
{
    // The current game layout has been verified:
    //   playerAddress + 0x88 = slot 0 item ID (32-bit)
    //   playerAddress + 0x8C = slot 0 value  (32-bit)
    //   playerAddress + 0x90 = slot 1 item ID
    //   playerAddress + 0x94 = slot 1 value
    constexpr uintptr_t FirstSlotOffset = 0x88;
    constexpr uintptr_t SlotStride = 0x08;

    // Kept from the existing PoC's configured box size.
    constexpr std::size_t SlotCount = 0x100;

    struct Slot
    {
        std::int32_t itemId = 0;
        std::int32_t value = 0;
    };

    // Reads or writes one slot using the current PlayerObject pointer.
    // slotAddress, when supplied, receives the address of the slot's item ID.
    bool TryReadSlot(std::size_t slotIndex, Slot& slot,
                     uintptr_t* slotAddress = nullptr);

    bool TryWriteSlot(std::size_t slotIndex, const Slot& slot,
                      uintptr_t* slotAddress = nullptr);

    // Calls the game's native Item Box setter for bank 0.
    // The target slot must be valid; callers should check whether it is empty first.
    bool TrySetSlotNative(std::size_t slotIndex, const Slot& slot);
}
