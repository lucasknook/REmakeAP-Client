#include "box.h"
#include "player.h"

namespace
{
    bool TryGetSlotAddress(std::size_t slotIndex, uintptr_t& address)
    {
        address = 0;

        if (slotIndex >= Box::SlotCount)
            return false;

        uintptr_t playerAddress = 0;
        if (!Player::TryGetPlayerAddress(playerAddress))
            return false;

        address = playerAddress
            + Box::FirstSlotOffset
            + static_cast<uintptr_t>(slotIndex) * Box::SlotStride;

        return true;
    }
}

namespace Box
{
    bool TryReadSlot(std::size_t slotIndex, Slot& slot, uintptr_t* slotAddress)
    {
        uintptr_t address = 0;
        if (!TryGetSlotAddress(slotIndex, address))
            return false;

        Slot readSlot{};
        SIZE_T bytesRead = 0;
        const BOOL succeeded = ReadProcessMemory(
            GetCurrentProcess(),
            reinterpret_cast<LPCVOID>(address),
            &readSlot,
            sizeof(readSlot),
            &bytesRead);

        if (succeeded == FALSE || bytesRead != sizeof(readSlot))
            return false;

        slot = readSlot;

        if (slotAddress != nullptr)
            *slotAddress = address;

        return true;
    }

    bool TryWriteSlot(std::size_t slotIndex, const Slot& slot, uintptr_t* slotAddress)
    {
        uintptr_t address = 0;
        if (!TryGetSlotAddress(slotIndex, address))
            return false;

        SIZE_T bytesWritten = 0;
        const BOOL succeeded = WriteProcessMemory(
            GetCurrentProcess(),
            reinterpret_cast<LPVOID>(address),
            &slot,
            sizeof(slot),
            &bytesWritten);

        if (succeeded == FALSE || bytesWritten != sizeof(slot))
            return false;

        if (slotAddress != nullptr)
            *slotAddress = address;

        return true;
    }

    bool TrySetSlotNative(std::size_t slotIndex, const Slot& slot)
    {
        // This native function accepts a bank and a slot separately.
        // For now, we only expose bank 0 and its 256 slots.
        if (slotIndex >= SlotCount)
            return false;

        uintptr_t playerAddress = 0;
        if (!Player::TryGetPlayerAddress(playerAddress))
            return false;

        constexpr uintptr_t SetItemBoxSlotRva = 0xEF260;
        HMODULE exe = GetModuleHandleW(nullptr);
        if (exe == nullptr)
            return false;

        const uintptr_t functionAddress =
            reinterpret_cast<uintptr_t>(exe) + SetItemBoxSlotRva;

        // Verify the known function prologue: push esi; mov esi, ecx.
        const BYTE expectedBytes[] = { 0x56, 0x8B, 0xF1 };
        BYTE actualBytes[sizeof(expectedBytes)]{};
        SIZE_T bytesRead = 0;

        if (!ReadProcessMemory(
                GetCurrentProcess(),
                reinterpret_cast<LPCVOID>(functionAddress),
                actualBytes,
                sizeof(actualBytes),
                &bytesRead) ||
            bytesRead != sizeof(actualBytes))
        {
            return false;
        }

        for (size_t i = 0; i < sizeof(expectedBytes); ++i)
        {
            if (actualBytes[i] != expectedBytes[i])
                return false;
        }

        // Win32 x86: ECX = this, four explicit arguments on the stack.
        // The target ends with RET 0x10, matching __thiscall.
        using SetItemBoxSlotFn =
            void(__thiscall*)(void*, int, int, int, int);

        const auto setItemBoxSlot =
            reinterpret_cast<SetItemBoxSlotFn>(functionAddress);

        setItemBoxSlot(
            reinterpret_cast<void*>(playerAddress),
            0,                              // bank
            static_cast<int>(slotIndex),    // slot
            slot.itemId,
            slot.value);

        return true;
    }
}
