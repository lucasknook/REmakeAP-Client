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
