#include "map.h"

bool Map::TryReadLocationFlags(std::array<uint8_t, LocationFlagsSize>& flags) {
    uintptr_t stateRootAddress = 0;
    SIZE_T bytesRead = 0;

    const BOOL pointerRead = ReadProcessMemory(
        GetCurrentProcess(),
        reinterpret_cast<LPCVOID>(StateRootPointerAddress),
        &stateRootAddress,
        sizeof(stateRootAddress),
        &bytesRead
    );

    if (pointerRead == FALSE || bytesRead != sizeof(stateRootAddress) || stateRootAddress == 0) {
        return false;
    }

    const uintptr_t locationFlagsAddress = stateRootAddress + LocationFlagsOffset;
    bytesRead = 0;

    const BOOL flagsRead = ReadProcessMemory(
        GetCurrentProcess(),
        reinterpret_cast<LPCVOID>(locationFlagsAddress),
        flags.data(),
        flags.size(),
        &bytesRead
    );

    return flagsRead != FALSE && bytesRead == flags.size();
}
