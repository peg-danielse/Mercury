#pragma once

#include <cstdint>
#include <optional>
#include <string>
#include <string_view>

std::string http_response(int status, std::string_view reason, std::string_view body,
                          std::string_view content_type = "text/plain");

std::string request_target(const std::string& request);

// JSON string contents: quotes, backslashes, and control characters escaped.
std::string json_escape(std::string_view text);

// POST JSON to an http://IPv4:port/path URL. False on a bad URL, a connect or send failure, or a non-2xx status.
// Connect and read time out after one second.
bool http_post(std::string_view url, std::string_view body);

// Answers "ping" and GET /ping with "pong". Empty when the request is not a ping.
std::optional<std::string> ping_route(const std::string& request);

// Bind listen_addr:port (an IPv4 address; 0.0.0.0 is every interface) and answer one connection at a time
// with route, on this thread. Never returns.
void serve(std::uint16_t port, std::string_view name, std::string (*route)(const std::string& request),
           std::string_view listen_addr = "127.0.0.1");
