#include <WinSock2.h>
#include <WS2tcpip.h>
#include <Windows.h>
#include <process.h>
#include <cstdint>
#include <array>
#include <cstdio>
#include <atomic>
#include <mutex>
#include <unordered_map>
#include <vector>
#include <cstring>
#include <initializer_list>
#include "functionDictionary.h"
#include "game/player.h"
#include "game/map.h"
#include "game/box.h"
#include "pendingRequests.h"
#include "external/nlohmann/json.hpp"

using json = nlohmann::json;
using std::string;
using std::size_t;
using std::vector;

#pragma comment(lib, "WS2_32.lib")

#define TITLE "RE1 Archipelago Server"
#define VERSION "0.1.0"

#define EVENTMESSAGE "event"
#define REQUESTMESSAGE "request"
#define RESPONSEMESSAGE "response"

enum State {
    DISCONNECTED,
    CONFIRMINGVERSION,
    CONNECTED
};

//Errors
//Errors to send to client
const int OUTDATEDCLIENTVERSION = 1001;
const int OUTDATEDDLLVERSION = 1002;
const int MALFORMEDMESSAGE = 1003;
const int ILLEGALMESSAGETYPE = 1004;
const int ILLEGALEVENTTYPE = 1005;
const int ILLEGALREQUESTTYPE = 1006;
const int NOTACCEPTINGMESSAGES = 1007;
//Internal errors
const int LOSTCONNECTION = 2001;
const int FAILEDTOSEND = 2002;

//File-wide variables
namespace {
    string multiworldId{};
    SOCKET client = INVALID_SOCKET;
    std::atomic<State> state{ DISCONNECTED };
    std::atomic<uint64_t> requestIdCounter{ 1 };
	std::mutex sendMutex;
    // Suppresses the local-death event caused by applying an incoming DeathLink.
    std::atomic<bool> suppressNextLocalDeath{ false };

    struct CompletedDelivery {
        int slotIndex;
        int32_t itemId;
        int32_t value;
    };
    std::mutex completedDeliveryMutex;
    std::unordered_map<uint64_t, CompletedDelivery> completedDeliveries;

    // APWorld location classification, indexed by raw Group 3 game flag.
    std::mutex locationDataMutex;
    std::unordered_map<uint16_t, bool> randomizedLocations;

    // Hook B pickup events use a small single-producer/single-consumer ring.
    // The game hook only enqueues a flag; socket/JSON work happens on a worker.
    constexpr uint32_t PickupQueueCapacity = 64;
    constexpr uint32_t PickupQueueMask = PickupQueueCapacity - 1;
    static_assert((PickupQueueCapacity & PickupQueueMask) == 0,
        "Pickup queue capacity must be a power of two");
    std::array<uint16_t, PickupQueueCapacity> pickupFlagQueue{};
    std::atomic<uint32_t> pickupQueueWrite{ 0 };
    std::atomic<uint32_t> pickupQueueRead{ 0 };
    std::atomic<uint32_t> droppedPickupEvents{ 0 };
    std::atomic<bool> pickupObservationHookInstalled{ false };
    uintptr_t pickupObservationCave = 0;

    constexpr uintptr_t PickupHookBRva = 0x1515A4;
    constexpr uintptr_t PickupHookBReturnRva = 0x1515A9;
    constexpr uintptr_t PickupHookBOriginalTargetRva = 0x149290;
    // Existing acquisition-completion path in the current Steam bhd.exe build.
    // Randomized pickups branch here after skipping the vanilla reward call.
    constexpr uintptr_t PickupHookBRandomizedCompleteRva = 0x151683;
    constexpr uintptr_t CurrentRoomRecordIndexOffset = 0x6864;
    constexpr uintptr_t CurrentItemIdOffset = 0x6244;
    constexpr uintptr_t RoomRecordCountOffset = 0x474;
    constexpr uintptr_t RoomRecordDataOffset = 0x480;
    constexpr uintptr_t RoomRecordBehaviorFlagsOffset = 0x31;
    constexpr uintptr_t RoomRecordGroup3FlagOffset = 0x32;
    constexpr uintptr_t RoomRecordItemIdOffset = 0x36;
}

//Declare Methods
void InitializeConnection();
int SendJsonMessage(json message);
json DecodeMessage(string message);
json CreateErrorMessage(int error);
unsigned int __stdcall ReceiverThread(LPVOID parameter);
void ProcessCommand(json command);
void SendErrorToClient(int error);
void InitiateDisconnection();
uint64_t GenerateRequestId();
void Handshake(string version, string title);
void DeliverItem(uint64_t deliveryId, int32_t itemId, int32_t value);
void SetLocationData(const json& args);
void TriggerDeathLinkReceived(string source, string cause);
unsigned int __stdcall PlayerStateMonitorThread(LPVOID parameter);
unsigned int __stdcall LocationFlagsMonitorThread(LPVOID parameter);
unsigned int __stdcall PickupEventSenderThread(LPVOID parameter);
bool InstallPickupObservationHook();
extern "C" __declspec(noinline) int __cdecl QueuePickupFlag(uint32_t gameFlag) noexcept;
extern "C" __declspec(noinline) int __cdecl ShouldSuppressVanillaReward(uint32_t gameFlag) noexcept;


namespace {
    void AppendRel32Instruction(std::vector<uint8_t>& code, uint8_t opcode,
        uintptr_t instructionAddress, uintptr_t targetAddress) {
        code.push_back(opcode);
        const uint32_t nextInstruction = static_cast<uint32_t>(
            instructionAddress + code.size() + 4
        );
        const uint32_t displacement = static_cast<uint32_t>(targetAddress) - nextInstruction;
        for (unsigned int i = 0; i < 4; ++i) {
            code.push_back(static_cast<uint8_t>((displacement >> (i * 8)) & 0xFF));
        }
    }

    bool BuildPickupObservationCave(uintptr_t caveAddress,
        std::vector<uint8_t>& code) {
        std::vector<size_t> vanillaBranches;
        size_t randomizedBranch = 0;

        auto emit = [&](std::initializer_list<uint8_t> bytes) {
            code.insert(code.end(), bytes.begin(), bytes.end());
        };
        auto branchToVanilla = [&](uint8_t opcode) {
            code.push_back(opcode);
            vanillaBranches.push_back(code.size());
            code.push_back(0);
        };

        // Preserve all general-purpose registers and EFLAGS while inspecting
        // the current RoomRecord. The original reward call is made only after
        // the classification decision.
        emit({ 0x9C, 0x60 });                         // pushfd; pushad
        emit({ 0x8B, 0x86, 0x64, 0x68, 0x00, 0x00 }); // mov eax,[esi+6864]
        emit({ 0x85, 0xC0 });                         // test eax,eax
        branchToVanilla(0x78);                       // js vanilla (negative index)
        emit({ 0x8B, 0x15, 0xC8, 0x2F, 0xCF, 0x00 }); // mov edx,[00CF2FC8]
        emit({ 0x85, 0xD2 });                         // test edx,edx
        branchToVanilla(0x74);                       // jz vanilla
        emit({ 0x3B, 0x82, 0x74, 0x04, 0x00, 0x00 }); // cmp eax,[edx+474]
        branchToVanilla(0x73);                       // jae vanilla
        emit({ 0x8B, 0x92, 0x80, 0x04, 0x00, 0x00 }); // mov edx,[edx+480]
        emit({ 0x85, 0xD2 });                         // test edx,edx
        branchToVanilla(0x74);                       // jz vanilla
        emit({ 0x8B, 0x14, 0x82 });                   // mov edx,[edx+eax*4]
        emit({ 0x85, 0xD2 });                         // test edx,edx
        branchToVanilla(0x74);                       // jz vanilla
        emit({ 0xF6, 0x42, 0x31, 0x20 });             // test byte [edx+31],20
        branchToVanilla(0x75);                       // jnz vanilla (not a normal pickup)
        emit({ 0x0F, 0xB7, 0x4A, 0x36 });             // movzx ecx,word [edx+36]
        emit({ 0x3B, 0x8E, 0x44, 0x62, 0x00, 0x00 }); // cmp ecx,[esi+6244]
        branchToVanilla(0x75);                       // jne vanilla
        emit({ 0x0F, 0xB7, 0x42, 0x32 });             // movzx eax,word [edx+32]
        emit({ 0x85, 0xC0 });                         // test eax,eax
        branchToVanilla(0x74);                       // jz vanilla (zero is sentinel)
        emit({ 0x3D, 0x00, 0x02, 0x00, 0x00 });       // cmp eax,512
        branchToVanilla(0x73);                       // jae vanilla

        // Queue the physical pickup and classify it using the APWorld table.
        // Unknown/unloaded flags return false and therefore retain vanilla.
        emit({ 0x50 });                               // push eax (gameFlag)
        AppendRel32Instruction(code, 0xE8, caveAddress,
            reinterpret_cast<uintptr_t>(&ShouldSuppressVanillaReward));
        emit({ 0x83, 0xC4, 0x04 });                   // add esp,4
        emit({ 0x85, 0xC0 });                         // test eax,eax
        code.push_back(0x75);                         // jnz randomized
        randomizedBranch = code.size();
        code.push_back(0);

        // Vanilla or unknown location: restore call-site context, execute the
        // original reward function, and resume immediately after its CALL.
        const size_t vanillaOffset = code.size();
        for (size_t displacementOffset : vanillaBranches) {
            const int displacement = static_cast<int>(vanillaOffset) -
                static_cast<int>(displacementOffset + 1);
            if (displacement < -128 || displacement > 127) return false;
            code[displacementOffset] = static_cast<uint8_t>(
                static_cast<int8_t>(displacement));
        }
        emit({ 0x61, 0x9D });                         // popad; popfd
        AppendRel32Instruction(code, 0xE8, caveAddress,
            reinterpret_cast<uintptr_t>(GetModuleHandleA("bhd.exe")) + PickupHookBOriginalTargetRva);
        AppendRel32Instruction(code, 0xE9, caveAddress,
            reinterpret_cast<uintptr_t>(GetModuleHandleA("bhd.exe")) + PickupHookBReturnRva);

        // Randomized location: preserve the game's normal completion path,
        // but do not execute the vanilla reward implementation.
        const size_t randomizedOffset = code.size();
        const int randomizedDisplacement = static_cast<int>(randomizedOffset) -
            static_cast<int>(randomizedBranch + 1);
        if (randomizedDisplacement < -128 || randomizedDisplacement > 127) return false;
        code[randomizedBranch] = static_cast<uint8_t>(
            static_cast<int8_t>(randomizedDisplacement));

        emit({ 0x61, 0x9D });                         // popad; popfd
        AppendRel32Instruction(code, 0xE9, caveAddress,
            reinterpret_cast<uintptr_t>(GetModuleHandleA("bhd.exe")) + PickupHookBRandomizedCompleteRva);
        return true;
    }
}

extern "C" __declspec(noinline) int __cdecl QueuePickupFlag(uint32_t gameFlag) noexcept {
    if (gameFlag >= 512) return 0;

    const uint32_t writeIndex = pickupQueueWrite.load(std::memory_order_relaxed);
    const uint32_t nextWrite = (writeIndex + 1) & PickupQueueMask;
    if (nextWrite == pickupQueueRead.load(std::memory_order_acquire)) {
        droppedPickupEvents.fetch_add(1, std::memory_order_relaxed);
        return false;
    }

    pickupFlagQueue[writeIndex] = static_cast<uint16_t>(gameFlag);
    pickupQueueWrite.store(nextWrite, std::memory_order_release);
    return true;
}

extern "C" __declspec(noinline) int __cdecl ShouldSuppressVanillaReward(uint32_t gameFlag) noexcept {
    if (gameFlag >= 512) return 0;

    // Never consume a randomized pickup unless its location event was
    // successfully queued for Python. Queue overflow therefore fails safe.
    if (!QueuePickupFlag(gameFlag)) return 0;

    // Missing data and unknown flags must never suppress a vanilla reward.
    std::lock_guard<std::mutex> lock(locationDataMutex);
    const auto classification = randomizedLocations.find(
        static_cast<uint16_t>(gameFlag));
    return classification != randomizedLocations.end() && classification->second
        ? 1
        : 0;
}

bool InstallPickupObservationHook() {
#if defined(_WIN64)
    OutputDebugStringA("REmakeAP: pickup observation hook requires the Win32 build.\n");
    return false;
#else
    if (pickupObservationHookInstalled.load()) return true;

    HMODULE gameModule = GetModuleHandleA("bhd.exe");
    if (gameModule == nullptr) {
        OutputDebugStringA("REmakeAP: bhd.exe module was not found; pickup hook not installed.\n");
        return false;
    }

    const uintptr_t moduleBase = reinterpret_cast<uintptr_t>(gameModule);
    const uintptr_t hookAddress = moduleBase + PickupHookBRva;
    const uint8_t expectedBytes[5] = { 0xE8, 0xE7, 0x7C, 0xFF, 0xFF };

    if (std::memcmp(reinterpret_cast<const void*>(hookAddress),
        expectedBytes, sizeof(expectedBytes)) != 0) {
        OutputDebugStringA("REmakeAP: Hook B bytes do not match the expected Steam executable; hook not installed.\n");
        return false;
    }

    constexpr size_t CaveSize = 0x400;
    void* caveMemory = VirtualAlloc(nullptr, CaveSize,
        MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE);
    if (caveMemory == nullptr) {
        OutputDebugStringA("REmakeAP: could not allocate pickup hook code cave.\n");
        return false;
    }

    const uintptr_t caveAddress = reinterpret_cast<uintptr_t>(caveMemory);
    std::vector<uint8_t> caveCode;
    if (!BuildPickupObservationCave(caveAddress, caveCode) || caveCode.size() > CaveSize) {
        VirtualFree(caveMemory, 0, MEM_RELEASE);
        OutputDebugStringA("REmakeAP: failed to build pickup observation code cave.\n");
        return false;
    }

    std::memcpy(caveMemory, caveCode.data(), caveCode.size());
    if (!FlushInstructionCache(GetCurrentProcess(), caveMemory, caveCode.size())) {
        VirtualFree(caveMemory, 0, MEM_RELEASE);
        OutputDebugStringA("REmakeAP: failed to flush pickup code cave.\n");
        return false;
    }

    uint8_t patch[5] = { 0xE9 };
    const uint32_t patchNext = static_cast<uint32_t>(hookAddress + sizeof(patch));
    const uint32_t patchDisplacement = static_cast<uint32_t>(caveAddress) - patchNext;
    std::memcpy(patch + 1, &patchDisplacement, sizeof(patchDisplacement));

    DWORD oldProtection = 0;
    if (!VirtualProtect(reinterpret_cast<void*>(hookAddress), sizeof(patch),
        PAGE_EXECUTE_READWRITE, &oldProtection)) {
        VirtualFree(caveMemory, 0, MEM_RELEASE);
        OutputDebugStringA("REmakeAP: could not change Hook B page protection.\n");
        return false;
    }

    std::memcpy(reinterpret_cast<void*>(hookAddress), patch, sizeof(patch));
    const BOOL flushed = FlushInstructionCache(GetCurrentProcess(),
        reinterpret_cast<void*>(hookAddress), sizeof(patch));
    DWORD ignoredProtection = 0;
    VirtualProtect(reinterpret_cast<void*>(hookAddress), sizeof(patch),
        oldProtection, &ignoredProtection);

    if (!flushed) {
        // The patch is already installed; keep the cave allocated so the
        // game cannot jump into freed memory. Report failure for diagnostics.
        pickupObservationCave = caveAddress;
        OutputDebugStringA("REmakeAP: Hook B was patched but instruction-cache flush failed.\n");
        return false;
    }

    pickupObservationCave = caveAddress;
    pickupObservationHookInstalled.store(true);
    OutputDebugStringA("REmakeAP: Hook B pickup classification and reward suppression installed.\n");
    return true;
#endif
}

unsigned int __stdcall PickupEventSenderThread(LPVOID parameter) {
    while (true) {
        if (state.load() == CONNECTED && client != INVALID_SOCKET) {
            const uint32_t readIndex = pickupQueueRead.load(std::memory_order_relaxed);
            const uint32_t writeIndex = pickupQueueWrite.load(std::memory_order_acquire);
            if (readIndex != writeIndex) {
                const uint16_t gameFlag = pickupFlagQueue[readIndex];
                json message = {
                    {"messageType", EVENTMESSAGE},
                    {"eventType", "locationPickedUp"},
                    {"args", {{"gameFlag", gameFlag}}}
                };
                if (SendJsonMessage(message) == 0) {
                    pickupQueueRead.store((readIndex + 1) & PickupQueueMask,
                        std::memory_order_release);
                }
            }
        }
        Sleep(20);
    }
    return 0;
}

unsigned int __stdcall ModThread(LPVOID parameter) {

    //Initialize WinSock2
    WSADATA data;
    int error = WSAStartup(MAKEWORD(2,2), &data);
    if (error != 0) {
        MessageBoxA(NULL, "WinSock2 failed to start.", "Fatal Error", MB_OK | MB_ICONERROR);
        return 1;
    }

    InstallPickupObservationHook();
    HANDLE pickupSenderThread = reinterpret_cast<HANDLE>(
        _beginthreadex(nullptr, 0, PickupEventSenderThread, nullptr, 0, nullptr)
    );
    if (pickupSenderThread != nullptr) CloseHandle(pickupSenderThread);

    SOCKET server = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);

    if(server == INVALID_SOCKET) {
        MessageBoxA(NULL, "Failed to create socket.", "Fatal Error", MB_OK | MB_ICONERROR);
        return 1;
	}

    //Create address of "127.0.0.1:52451"
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_port = htons(52451);
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);

    //Bind socket
    bind(server, (sockaddr*)&address, sizeof(address));
    listen(server, 1);

    state = DISCONNECTED;

    //Wait for connection from Client
    while (true) {
        client = accept(server, NULL, NULL);
        state = CONFIRMINGVERSION;
        HANDLE receiverThread = (HANDLE)_beginthreadex(NULL, 0, ReceiverThread, NULL, 0, nullptr);
        InitializeConnection();

        //If connection ends
        DWORD receiverThreadResult = WaitForSingleObject(receiverThread, INFINITE);
        CloseHandle(receiverThread);
        closesocket(client);
        client = INVALID_SOCKET;
    }
    return 0;
}

unsigned int __stdcall ReceiverThread(LPVOID parameter) {
    //Thread for Receiving Commands
    string receivedMessages = "";
    while (true) {
        //Continuously append received bytes to receivedMessages
        char receivedBuffer[1024];
        int receivedBytes = recv(client, receivedBuffer, sizeof(receivedBuffer), 0);
        if (receivedBytes == 0 || receivedBytes == SOCKET_ERROR) {
            InitiateDisconnection();
            return 0;
        }
        receivedMessages.append(receivedBuffer, static_cast<size_t>(receivedBytes));

		//If a terminating newline is found, process the command
        while (receivedMessages.find('\n') != string::npos) {
            size_t index = receivedMessages.find('\n');
            string commandString = receivedMessages.substr(0, index);
            json command = DecodeMessage(commandString);
            if (!command.is_null()) ProcessCommand(command);
            receivedMessages = receivedMessages.substr(index+1);
        }
    }
    return 0;
}

void ProcessCommand(json command) {
    switch (state) {

    //Valid Confirming Version Commands
    case CONFIRMINGVERSION:
        //Event Messages
        if (command["messageType"] == EVENTMESSAGE) {
            SendErrorToClient(ILLEGALMESSAGETYPE);
        }
        //Request Messages
        else if (command["messageType"] == REQUESTMESSAGE) {
            SendErrorToClient(ILLEGALMESSAGETYPE);
		}
        //Response Messages
        else if (command["messageType"] == RESPONSEMESSAGE) {
            if (!command.contains("responseId") || !command["responseId"].is_number_unsigned()) {
                SendErrorToClient(MALFORMEDMESSAGE);
                return;
            }
            uint64_t requestId = command["responseId"].get<std::uint64_t>();
            string callbackCommand = PopPendingRequest(requestId);
            if (callbackCommand.empty()) {
                SendErrorToClient(MALFORMEDMESSAGE);
                return;
            }
            //Response Commands
            if (callbackCommand == "handshake") {
                if (!VerifyFunctionArguments("handshake", command["args"])) {
                    SendErrorToClient(MALFORMEDMESSAGE);
                    return;
                }
                Handshake(command["args"]["version"], command["args"]["title"]);
            }
        }
        else SendErrorToClient(MALFORMEDMESSAGE);
        break;
    //Valid Connected Commands
    case CONNECTED:
        //Event Messages
        if(command["messageType"] == EVENTMESSAGE) {
            if (!command.contains("eventType") || !command["eventType"].is_string()) {
                SendErrorToClient(MALFORMEDMESSAGE);
                return;
            }
            string eventType = command["eventType"];
            if (!VerifyFunctionArguments(eventType, command["args"])) {
                SendErrorToClient(MALFORMEDMESSAGE);
                return;
            }
            //Event Commands
            else if (eventType == "deliverItem") {
                const json& args = command["args"];
                if (!args["deliveryId"].is_number_integer() ||
                    !args["itemId"].is_number_integer() ||
                    !args["value"].is_number_integer()) {
                    SendErrorToClient(MALFORMEDMESSAGE);
                    return;
                }

                const auto rawDeliveryId = args["deliveryId"].get<int64_t>();
                const auto rawItemId = args["itemId"].get<int64_t>();
                const auto rawValue = args["value"].get<int64_t>();

                if (rawDeliveryId < 0 ||
                    rawItemId < 0 || rawItemId > INT32_MAX ||
                    rawValue < 0 || rawValue > INT32_MAX) {
                    SendErrorToClient(MALFORMEDMESSAGE);
                    return;
                }

                DeliverItem(
                    static_cast<uint64_t>(rawDeliveryId),
                    static_cast<int32_t>(rawItemId),
                    static_cast<int32_t>(rawValue));
            }
            else if (eventType == "deathLinkReceived") {
                if (!command["args"]["source"].is_string() || !command["args"]["cause"].is_string()) {
                    SendErrorToClient(MALFORMEDMESSAGE);
                    return;
                }
                TriggerDeathLinkReceived(command["args"]["source"].get<string>(), command["args"]["cause"].get<string>());
            }
            else if (eventType == "setLocationData") {
                SetLocationData(command["args"]);
            }
        }
        //Request Messages
        else if (command["messageType"] == REQUESTMESSAGE) {
            SendErrorToClient(ILLEGALMESSAGETYPE);
		}
		//Response Messages
        else if (command["messageType"] == RESPONSEMESSAGE) {
            SendErrorToClient(ILLEGALMESSAGETYPE);
		}
        else SendErrorToClient(ILLEGALMESSAGETYPE);
		break;
    default:
        SendErrorToClient(ILLEGALMESSAGETYPE);
        break;
    }
    return;
}

void InitializeConnection() {
    json handshakeRequest = {
        {"messageType", REQUESTMESSAGE},
        {"requestId", GenerateRequestId()},
        {"requestType", "requestHandshake"}
	};

    AddPendingRequest(handshakeRequest["requestId"], "handshake");
    SendJsonMessage(handshakeRequest);
	return;
}

void SendErrorToClient(int error) {
    json message = CreateErrorMessage(error);
    if (client != INVALID_SOCKET) SendJsonMessage(message);
    else {
        //Fail Silently
    }
    return;
}

int SendJsonMessage(json message) {
	std::lock_guard lock(sendMutex);
    string outgoing = message.dump();
    //Append newline terminator
    outgoing.push_back('\n');

    size_t size = outgoing.size();
    size_t sizeSent = 0;

    while (sizeSent < size) {
        int sent = send(client, outgoing.data() + sizeSent, size - sizeSent, 0);
        if (sent == SOCKET_ERROR || sent == 0) {
            InitiateDisconnection();
            return FAILEDTOSEND;
        }
        sizeSent += sent;
    }
    return 0;
}

void InitiateDisconnection() {
    if (state == DISCONNECTED) return;
    shutdown(client, SD_BOTH);
    state = DISCONNECTED;
    ClearPendingRequests();
    {
        std::lock_guard<std::mutex> lock(locationDataMutex);
        randomizedLocations.clear();
    }
    return;
}

json DecodeMessage(string message) {
    json messageJson = json::parse(message, nullptr, false);
    if (messageJson.is_discarded()) {
        SendErrorToClient(MALFORMEDMESSAGE);
        return nullptr;
    }
    if (!messageJson.contains("messageType") || !messageJson["messageType"].is_string()) {
        SendErrorToClient(MALFORMEDMESSAGE);
        return nullptr;
    }
    return messageJson;
}

json CreateErrorMessage(int error) {
    json errorJson = {
        {"messageType", "event"},
		{"eventType", "error"},
        {
            "args",
            {
                {"errorId", error}
            }
        }
    };
    return errorJson;
}

uint64_t GenerateRequestId() {
	return requestIdCounter.fetch_add(1);
}

// COMMANDS
// ========
void Handshake(string version, string title) {

    //Compare Versions
    //================
    string dllVersion = VERSION;
	string clientVersion = version;
    vector<string> dllVersionParts;
	vector<string> clientVersionParts;
    size_t pos;

    while((pos = dllVersion.find('.')) != string::npos) {
        dllVersionParts.push_back(dllVersion.substr(0, pos));
        dllVersion.erase(0, pos + 1);
    }
	dllVersionParts.push_back(dllVersion); //Add the last part
    while((pos = clientVersion.find('.')) != string::npos) {
        clientVersionParts.push_back(clientVersion.substr(0, pos));
        clientVersion.erase(0, pos + 1);
	}
	clientVersionParts.push_back(clientVersion); //Add the last part
    int comparison = 0;
    for (int i = 0; i < dllVersionParts.size(); i++) {
        int dllNum = stoi(dllVersionParts[i]);
		int clientNum = stoi(clientVersionParts[i]);
        if (dllNum < clientNum) {
            comparison = -1;
            break;
        }
        else if (dllNum > clientNum) {
            comparison = 1;
            break;
		}
    }
    if(comparison > 0) {
        SendErrorToClient(OUTDATEDCLIENTVERSION);
        InitiateDisconnection();
    }
    else if (comparison < 0) {
        SendErrorToClient(OUTDATEDDLLVERSION);
        InitiateDisconnection();
    }
    else {
        //Complete Connection
        //Tell Client Handshake Confirmed
        json confirmation = {
            {"messageType", "event"},
            {"eventType", "handshakeConfirmed"},
            {"args", json::object()}
		};
        SendJsonMessage(confirmation);
        state = CONNECTED;
        HANDLE monitorThread = reinterpret_cast<HANDLE>(
            _beginthreadex(
                nullptr,
                0,
                PlayerStateMonitorThread,
                nullptr,
                0,
                nullptr
            )
            );

        if (monitorThread != nullptr) {
            CloseHandle(monitorThread);
        }
        // Physical pickup events now come from Hook B. Do not start the old
        // initial Group-3 flag scanner: save-file flags are not pickup events.
        json hookStatus = {
            {"messageType", EVENTMESSAGE},
            {"eventType", "print"},
            {"args", {{"messageToCopy", pickupObservationHookInstalled.load()
                ? "Pickup Hook B installed: randomized rewards are suppressed when location data is ready."
                : "WARNING: pickup Hook B was not installed; check the DLL debug output and executable build."}}}
        };
        SendJsonMessage(hookStatus);
	}
}

// Apply an incoming Archipelago DeathLink by setting the tested player-state byte to 4.
// The monitor suppresses the localDeath event caused by this write to avoid an echo.
void TriggerDeathLinkReceived(string source, string cause) {
    uint8_t currentState = 0;
    uintptr_t stateAddress = 0;

    if (!Player::TryReadPlayerState(currentState, stateAddress)) {
        json message = {
            {"messageType", EVENTMESSAGE},
            {"eventType", "print"},
            {"args", {{"messageToCopy", "Incoming DeathLink could not be applied: player-state address is unreadable."}}}
        };
        SendJsonMessage(message);
        return;
    }

    if (currentState == 4) {
        json message = {
            {"messageType", EVENTMESSAGE},
            {"eventType", "print"},
            {"args", {{"messageToCopy", "Incoming DeathLink received, but the player is already in the death state."}}}
        };
        SendJsonMessage(message);
        return;
    }

    // Arm suppression before writing so the monitor cannot report this as a local death.
    suppressNextLocalDeath.store(true);

    uintptr_t writtenAddress = 0;
    if (!Player::TryWritePlayerState(4, writtenAddress)) {
        suppressNextLocalDeath.store(false);
        json message = {
            {"messageType", EVENTMESSAGE},
            {"eventType", "print"},
            {"args", {{"messageToCopy", "Incoming DeathLink failed: could not write the player-state byte."}}}
        };
        SendJsonMessage(message);
        return;
    }

    string detail = "Incoming DeathLink from " + source + " applied.";
    if (!cause.empty()) {
        detail += " Cause: " + cause;
    }
    json message = {
        {"messageType", EVENTMESSAGE},
        {"eventType", "print"},
        {"args", {{"messageToCopy", detail}}}
    };
    SendJsonMessage(message);
}

// Read-only diagnostic for the candidate RE1 player-state address.
// This does not modify game memory.
unsigned int __stdcall PlayerStateMonitorThread(LPVOID parameter) {
    bool hasPreviousState = false;
    uint8_t previousState = 0;

    while (state.load() == CONNECTED) {
        uint8_t currentState = 0;
        uintptr_t stateAddress = 0;

        if (Player::TryReadPlayerState(currentState, stateAddress)) {
            if (!hasPreviousState || currentState != previousState) {
                // If the first sample already sees state 4, it may be an incoming
                // DeathLink applied before the monitor's first poll. Clear suppression
                // because this initial sample will not emit a localDeath event.
                if (!hasPreviousState && currentState == 4) {
                    suppressNextLocalDeath.exchange(false);
                }

                // Notify the Python client when a new death is detected.
                if (hasPreviousState &&
                    currentState == 4 &&
                    previousState != 4) {

                    if (suppressNextLocalDeath.exchange(false)) {
                        json suppressedMessage = {
                            {"messageType", EVENTMESSAGE},
                            {"eventType", "print"},
                            {"args", {
                                {"messageToCopy", "Incoming DeathLink caused this death; local DeathLink echo suppressed."}
                            }}
                        };
                        SendJsonMessage(suppressedMessage);
                    }
                    else {
                        json deathMessage = {
                            {"messageType", EVENTMESSAGE},
                            {"eventType", "localDeath"},
                            {"args", {
                                {"messageToCopy", "LOCAL_DEATH"}
                            }}
                        };
                        SendJsonMessage(deathMessage);
                    }
                }

                previousState = currentState;
                hasPreviousState = true;
            }
        }

        Sleep(100);
    }

    return 0;
}


// Poll location flags and report every set flag on the initial successful read,
// followed only by flags not previously reported on this DLL connection.
unsigned int __stdcall LocationFlagsMonitorThread(LPVOID parameter) {
    std::array<uint8_t, Map::LocationFlagsSize> flags{};
    std::array<uint8_t, Map::LocationFlagsSize> reported{};

    while (state.load() == CONNECTED) {
        if (Map::TryReadLocationFlags(flags)) {
            json newlyObservedFlags = json::array();

            for (std::size_t byteIndex = 0; byteIndex < flags.size(); ++byteIndex) {
                for (unsigned int bitIndex = 0; bitIndex < 8; ++bitIndex) {
                    const uint8_t mask = static_cast<uint8_t>(1u << bitIndex);
                    const bool isSet = (flags[byteIndex] & mask) != 0;
                    const bool wasReported = (reported[byteIndex] & mask) != 0;

                    if (isSet && !wasReported) {
                        newlyObservedFlags.push_back(
                            static_cast<unsigned int>(byteIndex * 8 + bitIndex)
                        );
                        reported[byteIndex] |= mask;
                    }
                }
            }

            if (!newlyObservedFlags.empty() && state.load() == CONNECTED) {
                json locationFlagsMessage = {
                    {"messageType", EVENTMESSAGE},
                    {"eventType", "locationFlagsChanged"},
                    {"args", {{"flags", newlyObservedFlags}}}
                };
                SendJsonMessage(locationFlagsMessage);
            }
        }
        // A failed read does not consume the initial scan; retry next poll.
        Sleep(100);
    }

    return 0;
}


void SetLocationData(const json& args) {
    if (!args.contains("locations") || !args["locations"].is_array()) {
        SendErrorToClient(MALFORMEDMESSAGE);
        return;
    }

    const json& entries = args["locations"];
    if (entries.empty() || entries.size() > 512) {
        SendErrorToClient(MALFORMEDMESSAGE);
        return;
    }

    std::unordered_map<uint16_t, bool> validated;
    for (const auto& entry : entries) {
        if (!entry.is_object() ||
            !entry.contains("gameFlag") || !entry["gameFlag"].is_number_integer() ||
            !entry.contains("randomized") || !entry["randomized"].is_boolean()) {
            SendErrorToClient(MALFORMEDMESSAGE);
            return;
        }

        const int gameFlag = entry["gameFlag"].get<int>();
        if (gameFlag < 0 || gameFlag >= 512 ||
            !validated.emplace(static_cast<uint16_t>(gameFlag), entry["randomized"].get<bool>()).second) {
            SendErrorToClient(MALFORMEDMESSAGE);
            return;
        }
    }

    {
        std::lock_guard<std::mutex> lock(locationDataMutex);
        randomizedLocations.swap(validated);
    }

    json confirmation = {
        {"messageType", EVENTMESSAGE},
        {"eventType", "locationDataReady"},
        {"args", {{"count", entries.size()}}}
    };
    SendJsonMessage(confirmation);
}

void DeliverItem(uint64_t deliveryId, int32_t itemId, int32_t value) {
    auto sendResult = [&](const string& status, int slotIndex, bool duplicate = false) {
        json result = {
            {"messageType", EVENTMESSAGE},
            {"eventType", "itemDeliveryResult"},
            {"args", {
                {"deliveryId", deliveryId},
                {"status", status},
                {"slotIndex", slotIndex},
                {"itemId", itemId},
                {"value", value},
                {"duplicate", duplicate}
            }}
        };
        SendJsonMessage(result);
    };

    // Replayed delivery IDs are acknowledged without inserting a duplicate.
    {
        std::lock_guard<std::mutex> lock(completedDeliveryMutex);
        const auto existing = completedDeliveries.find(deliveryId);
        if (existing != completedDeliveries.end()) {
            const CompletedDelivery& completed = existing->second;
            if (completed.itemId == itemId && completed.value == value) {
                sendResult("delivered", completed.slotIndex, true);
            }
            else {
                sendResult("id_conflict", -1);
            }
            return;
        }
    }

    if (itemId <= 0) {
        sendResult("invalid_item", -1);
        return;
    }

    // Subweapons use dedicated player counters rather than Item Box slots.
    // Route these native IDs before the ordinary Item Box path.
    const bool isSubweapon =
        itemId == Player::DaggerItemId
        || itemId == Player::FlashGrenadeItemId
        || itemId == Player::BatteryPackItemId;

    if (isSubweapon) {
        uint8_t mainMenuFlag = 0;
        uintptr_t mainMenuFlagAddress = 0;
        if (!Player::TryReadMainMenuFlag(mainMenuFlag, mainMenuFlagAddress)) {
            sendResult("menu_state_unavailable", -1);
            return;
        }
        if (mainMenuFlag == 0) {
            sendResult("blocked_mainmenu", -1);
            return;
        }
        if (mainMenuFlag != 1) {
            sendResult("menu_state_unavailable", -1);
            return;
        }

        uint8_t playerState = 0;
        uintptr_t stateAddress = 0;
        if (!Player::TryReadPlayerState(playerState, stateAddress)) {
            sendResult("state_unavailable", -1);
            return;
        }
        if (playerState == 16) {
            sendResult("blocked_itembox", -1);
            return;
        }

        if (!Player::TryAddSubweaponQuantity(
            itemId, static_cast<uint32_t>(value))) {
            sendResult("subweapon_counter_failed", -1);
            return;
        }

        {
            std::lock_guard<std::mutex> lock(completedDeliveryMutex);
            completedDeliveries[deliveryId] = {
                -1,
                itemId,
                value
            };
        }

        sendResult("delivered", -1);
        return;
    }

    // The discovered menu flag is 0 in the main menu and 1 in-game.
    // Fail closed if it cannot be read: never deliver while game state is uncertain.
    uint8_t mainMenuFlag = 0;
    uintptr_t mainMenuFlagAddress = 0;
    if (!Player::TryReadMainMenuFlag(mainMenuFlag, mainMenuFlagAddress)) {
        sendResult("menu_state_unavailable", -1);
        return;
    }
    if (mainMenuFlag == 0) {
        sendResult("blocked_mainmenu", -1);
        return;
    }
    if (mainMenuFlag != 1) {
        sendResult("menu_state_unavailable", -1);
        return;
    }

    uint8_t playerState = 0;
    uintptr_t stateAddress = 0;
    if (!Player::TryReadPlayerState(playerState, stateAddress)) {
        sendResult("state_unavailable", -1);
        return;
    }

    // State 16 is the Item Box/inventory state.
    if (playerState == 16) {
        sendResult("blocked_itembox", -1);
        return;
    }

    // Find the first empty slot. An empty slot has both fields set to zero.
    int emptySlotIndex = -1;
    for (size_t i = 0; i < Box::SlotCount; ++i) {
        Box::Slot current{};
        if (!Box::TryReadSlot(i, current)) {
            sendResult("slot_read_failed", -1);
            return;
        }

        if (current.itemId == 0 && current.value == 0) {
            emptySlotIndex = static_cast<int>(i);
            break;
        }
    }

    if (emptySlotIndex < 0) {
        sendResult("no_empty_slot", -1);
        return;
    }

    // Recheck both menu and Item Box state immediately before modifying the game.
    if (!Player::TryReadMainMenuFlag(mainMenuFlag, mainMenuFlagAddress)) {
        sendResult("menu_state_unavailable", -1);
        return;
    }
    if (mainMenuFlag == 0) {
        sendResult("blocked_mainmenu", -1);
        return;
    }
    if (mainMenuFlag != 1) {
        sendResult("menu_state_unavailable", -1);
        return;
    }

    if (!Player::TryReadPlayerState(playerState, stateAddress)) {
        sendResult("state_unavailable", -1);
        return;
    }
    if (playerState == 16) {
        sendResult("blocked_itembox", -1);
        return;
    }

    const Box::Slot incoming{ itemId, value };
    if (!Box::TrySetSlotNative(static_cast<size_t>(emptySlotIndex), incoming)) {
        sendResult("native_setter_failed", -1);
        return;
    }

    Box::Slot readBack{};
    if (!Box::TryReadSlot(static_cast<size_t>(emptySlotIndex), readBack)) {
        sendResult("readback_failed", emptySlotIndex);
        return;
    }

    if (readBack.itemId != itemId || readBack.value != value) {
        sendResult("readback_mismatch", emptySlotIndex);
        return;
    }

    {
        std::lock_guard<std::mutex> lock(completedDeliveryMutex);
        completedDeliveries[deliveryId] = {
            emptySlotIndex,
            itemId,
            value
        };
    }

    sendResult("delivered", emptySlotIndex);
}


// PROXY CODE
// ==========

//Create DirectInput8Create function pointer
typedef HRESULT(__stdcall* DirectInput8Create_t)(HINSTANCE, DWORD, REFIID, LPVOID*, LPUNKNOWN);
DirectInput8Create_t RealDirectInput8Create = nullptr;

//Proxy call for DirectInput8Create
extern "C" HRESULT __stdcall DirectInput8Create(HINSTANCE hinst, DWORD dwVersion, REFIID riidltf, LPVOID* ppvOut, LPUNKNOWN punkOuter) {
    if (RealDirectInput8Create == nullptr) {
        //Create a real dinput8.dll, forward call to it
        char systemPath[MAX_PATH];
        GetSystemDirectoryA(systemPath, MAX_PATH);
        strcat_s(systemPath, "\\dinput8.dll");

        HMODULE realDll = LoadLibraryA(systemPath);
        if (realDll) {
            RealDirectInput8Create = (DirectInput8Create_t)GetProcAddress(realDll, "DirectInput8Create");
            //Create our thread the first time DirectInput8Create is called
            HANDLE threadHandle = (HANDLE)_beginthreadex(NULL, 0, ModThread, NULL, 0, nullptr);
            CloseHandle(threadHandle);
        }
        else {
            return E_FAIL;
        }
    }

    return RealDirectInput8Create(hinst, dwVersion, riidltf, ppvOut, punkOuter);
}

BOOL APIENTRY DllMain( HMODULE hModule,
                       DWORD  ul_reason_for_call,
                       LPVOID lpReserved
                     )
{
    return TRUE;
}
