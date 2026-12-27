#include "player.h"

bool Player::TryReadPlayerState(uint8_t& value, uintptr_t& address) {
    uintptr_t playerAddress = 0;

    if (!Player::TryGetPlayerAddress(playerAddress)) {
        address = 0;
        return false;
    }

    address = playerAddress + PlayerStateOffset;

    SIZE_T bytesRead = 0;
    const BOOL succeeded = ReadProcessMemory(
        GetCurrentProcess(),
        reinterpret_cast<LPCVOID>(address),
        &value,
        sizeof(value),
        &bytesRead
    );

    return succeeded != FALSE && bytesRead == sizeof(value);
}

bool Player::TryReadMainMenuFlag(uint8_t& value, uintptr_t& address) {
    uintptr_t playerAddress = 0;

    if (!Player::TryGetPlayerAddress(playerAddress)) {
        address = 0;
        return false;
    }

    address = playerAddress + MainMenuFlagOffset;

    SIZE_T bytesRead = 0;
    const BOOL succeeded = ReadProcessMemory(
        GetCurrentProcess(),
        reinterpret_cast<LPCVOID>(address),
        &value,
        sizeof(value),
        &bytesRead
    );

    return succeeded != FALSE && bytesRead == sizeof(value);
}

bool Player::TryGetPlayerAddress(uintptr_t& playerAddress) {
    playerAddress = 0;

    SIZE_T bytesRead = 0;
    const BOOL succeeded = ReadProcessMemory(
        GetCurrentProcess(),
        reinterpret_cast<LPCVOID>(PlayerPointerAddress),
        &playerAddress,
        sizeof(playerAddress),
        &bytesRead
    );

    if (succeeded == FALSE || bytesRead != sizeof(playerAddress)) {
        playerAddress = 0;
        return false;
    }

    return playerAddress != 0;
}

bool Player::TryWritePlayerState(uint8_t value, uintptr_t& address) {
    uintptr_t playerAddress = 0;

    if (!Player::TryGetPlayerAddress(playerAddress)) {
        address = 0;
        return false;
    }

    address = playerAddress + PlayerStateOffset;

    SIZE_T bytesWritten = 0;
    const BOOL succeeded = WriteProcessMemory(
        GetCurrentProcess(),
        reinterpret_cast<LPVOID>(address),
        &value,
        sizeof(value),
        &bytesWritten
    );

    return succeeded != FALSE && bytesWritten == sizeof(value);
}


bool Player::TryAddSubweaponQuantity(int32_t itemId, uint32_t quantity) {
    if (quantity == 0) {
        return false;
    }

    uintptr_t counterOffset = 0;
    switch (itemId) {
    case DaggerItemId:
        counterOffset = DaggerQuantityOffset;
        break;
    case FlashGrenadeItemId:
    case BatteryPackItemId:
        counterOffset = CharacterSubweaponQuantityOffset;
        break;
    default:
        return false;
    }

    uintptr_t playerAddress = 0;
    if (!Player::TryGetPlayerAddress(playerAddress)) {
        return false;
    }

    const uintptr_t counterAddress = playerAddress + counterOffset;
    uint32_t currentQuantity = 0;
    SIZE_T bytesRead = 0;
    const BOOL readSucceeded = ReadProcessMemory(
        GetCurrentProcess(),
        reinterpret_cast<LPCVOID>(counterAddress),
        &currentQuantity,
        sizeof(currentQuantity),
        &bytesRead
    );

    if (readSucceeded == FALSE || bytesRead != sizeof(currentQuantity)) {
        return false;
    }

    if (quantity > 0xFFFFFFFFu - currentQuantity) {
        return false;
    }

    const uint32_t newQuantity = currentQuantity + quantity;
    SIZE_T bytesWritten = 0;
    const BOOL writeSucceeded = WriteProcessMemory(
        GetCurrentProcess(),
        reinterpret_cast<LPVOID>(counterAddress),
        &newQuantity,
        sizeof(newQuantity),
        &bytesWritten
    );

    if (writeSucceeded == FALSE || bytesWritten != sizeof(newQuantity)) {
        return false;
    }

    uint32_t verifiedQuantity = 0;
    bytesRead = 0;
    const BOOL verifySucceeded = ReadProcessMemory(
        GetCurrentProcess(),
        reinterpret_cast<LPCVOID>(counterAddress),
        &verifiedQuantity,
        sizeof(verifiedQuantity),
        &bytesRead
    );

    return verifySucceeded != FALSE
        && bytesRead == sizeof(verifiedQuantity)
        && verifiedQuantity == newQuantity;
}
