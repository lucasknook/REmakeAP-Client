#pragma once

#include <Windows.h>
#include <array>
#include <cstddef>
#include <cstdint>

namespace Map {
    // Address of the global pointer to the persistent game-state root.
    constexpr uintptr_t StateRootPointerAddress = 0x00CF2FC8;

    // The persistent location-flag bank contains 512 flags (64 bytes).
    constexpr uintptr_t LocationFlagsOffset = 0x2DC;
    constexpr std::size_t LocationFlagsSize = 0x40;

    // Reads the complete persistent location-flag bank.
    bool TryReadLocationFlags(std::array<uint8_t, LocationFlagsSize>& flags);
}
