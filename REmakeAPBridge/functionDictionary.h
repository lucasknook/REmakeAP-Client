#include "external/nlohmann/json.hpp"

#include <string>

#pragma once

bool VerifyFunctionArguments(const std::string& functionName, const nlohmann::json& args);
