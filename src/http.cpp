#include "http.hpp"

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

#include <cctype>
#include <iostream>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>

namespace {

class Socket {
 public:
  explicit Socket(int fd) : fd_(fd) {}
  ~Socket() {
    if (fd_ >= 0) {
      ::close(fd_);
    }
  }
  Socket(const Socket&) = delete;
  Socket& operator=(const Socket&) = delete;

  int get() const { return fd_; }

 private:
  int fd_;
};

std::string trim(std::string value) {
  while (!value.empty() && std::isspace(static_cast<unsigned char>(value.back())) != 0) {
    value.pop_back();
  }
  std::size_t start = 0;
  while (start < value.size() && std::isspace(static_cast<unsigned char>(value[start])) != 0) {
    ++start;
  }
  return value.substr(start);
}

std::string http_target(const std::string& request) {
  const auto line_end = request.find("\r\n");
  const auto line = request.substr(0, line_end == std::string::npos ? request.size() : line_end);
  std::istringstream first(line);
  std::string method;
  std::string target;
  first >> method >> target;
  return target;
}

bool is_ping(const std::string& request) {
  const auto line_end = request.find("\r\n");
  const auto line = request.substr(0, line_end == std::string::npos ? request.size() : line_end);
  if (trim(line) == "ping") {
    return true;
  }

  if (http_target(request) == "/ping") {
    return true;
  }

  const auto header_end = request.find("\r\n\r\n");
  if (header_end == std::string::npos) {
    return false;
  }
  return trim(request.substr(header_end + 4)) == "ping";
}

std::string read_request(int fd) {
  std::string request;
  char buffer[1024];
  while (request.find("\r\n\r\n") == std::string::npos) {
    const auto n = ::recv(fd, buffer, sizeof(buffer), 0);
    if (n == 0) {
      break;
    }
    if (n < 0) {
      throw std::runtime_error("recv failed");
    }
    request.append(buffer, static_cast<std::size_t>(n));
    if (request.size() > 65536) {
      throw std::runtime_error("request too large");
    }
  }

  const auto header_end = request.find("\r\n\r\n");
  if (header_end == std::string::npos) {
    return request;
  }

  std::size_t content_length = 0;
  const auto headers = request.substr(0, header_end);
  const auto key = headers.find("Content-Length:");
  if (key != std::string::npos) {
    content_length = static_cast<std::size_t>(std::stoul(headers.substr(key + 15)));
  }
  const auto body_at = header_end + 4;
  while (request.size() - body_at < content_length) {
    const auto n = ::recv(fd, buffer, sizeof(buffer), 0);
    if (n <= 0) {
      break;
    }
    request.append(buffer, static_cast<std::size_t>(n));
  }
  return request;
}

void send_all(int fd, std::string_view message) {
  while (!message.empty()) {
    const auto n = ::send(fd, message.data(), message.size(), MSG_NOSIGNAL);
    if (n < 0) {
      throw std::runtime_error("send failed");
    }
    message.remove_prefix(static_cast<std::size_t>(n));
  }
}

}  // namespace

std::string request_target(const std::string& request) { return http_target(request); }

std::string json_escape(std::string_view text) {
  std::string out;
  out.reserve(text.size());
  for (const unsigned char c : text) {
    switch (c) {
      case '"':
        out += "\\\"";
        break;
      case '\\':
        out += "\\\\";
        break;
      case '\n':
        out += "\\n";
        break;
      case '\r':
        out += "\\r";
        break;
      case '\t':
        out += "\\t";
        break;
      default:
        if (c < 0x20) {
          constexpr char hex[] = "0123456789abcdef";
          out += "\\u00";
          out += hex[c >> 4];
          out += hex[c & 0xf];
        } else {
          out += static_cast<char>(c);
        }
        break;
    }
  }
  return out;
}

namespace {

bool parse_http_url(std::string_view url, std::string& host, int& port, std::string& path) {
  constexpr std::string_view prefix = "http://";
  if (!url.starts_with(prefix)) {
    return false;
  }
  url.remove_prefix(prefix.size());
  const auto slash = url.find('/');
  if (slash == std::string_view::npos || slash == 0) {
    return false;
  }
  const auto hostport = url.substr(0, slash);
  path.assign(url.substr(slash));
  const auto colon = hostport.rfind(':');
  if (colon == std::string_view::npos || colon == 0 || colon + 1 >= hostport.size()) {
    return false;
  }
  host.assign(hostport.substr(0, colon));
  try {
    std::size_t used = 0;
    const auto text = std::string(hostport.substr(colon + 1));
    port = std::stoi(text, &used);
    if (used != text.size() || port < 1 || port > 65535) {
      return false;
    }
  } catch (const std::exception&) {
    return false;
  }
  in_addr parsed{};
  return ::inet_pton(AF_INET, host.c_str(), &parsed) == 1;
}

}  // namespace

bool http_post(std::string_view url, std::string_view body) {
  std::string host;
  std::string path;
  int port = 0;
  if (!parse_http_url(url, host, port, path)) {
    return false;
  }
  Socket client{::socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0)};
  if (client.get() < 0) {
    return false;
  }
  timeval timeout{};
  timeout.tv_sec = 1;
  ::setsockopt(client.get(), SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
  ::setsockopt(client.get(), SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));

  sockaddr_in address{};
  address.sin_family = AF_INET;
  address.sin_port = htons(static_cast<std::uint16_t>(port));
  if (::inet_pton(AF_INET, host.c_str(), &address.sin_addr) != 1) {
    return false;
  }
  if (::connect(client.get(), reinterpret_cast<sockaddr*>(&address), sizeof(address)) < 0) {
    return false;
  }
  std::ostringstream request;
  request << "POST " << path << " HTTP/1.1\r\n"
          << "Host: " << host << ':' << port << "\r\n"
          << "Content-Type: application/json\r\n"
          << "Content-Length: " << body.size() << "\r\n"
          << "Connection: close\r\n\r\n";
  const auto header = request.str();
  try {
    send_all(client.get(), header);
    send_all(client.get(), body);
  } catch (const std::exception&) {
    return false;
  }
  char buffer[128];
  const auto n = ::recv(client.get(), buffer, sizeof(buffer), 0);
  if (n < 12) {
    return false;
  }
  const std::string line(buffer, static_cast<std::size_t>(n));
  return line.starts_with("HTTP/1.1 2");
}

std::string http_response(int status, std::string_view reason, std::string_view body,
                          std::string_view content_type) {
  std::ostringstream out;
  out << "HTTP/1.1 " << status << ' ' << reason << "\r\n"
      << "Content-Type: " << content_type << "\r\n"
      << "Content-Length: " << body.size() << "\r\n"
      << "Connection: close\r\n"
      << "\r\n"
      << body;
  return out.str();
}

std::optional<std::string> ping_route(const std::string& request) {
  if (!is_ping(request)) {
    return std::nullopt;
  }
  return http_response(200, "OK", "pong");
}

namespace {

// Read one connection, run route, and write the response. Closes fd.
void handle_client(int fd, std::string (*route)(const std::string& request)) {
  Socket client{fd};
  try {
    const auto request = read_request(client.get());
    if (request_target(request).empty()) {
      return;
    }
    send_all(client.get(), route(request));
  } catch (const std::exception& error) {
    std::cerr << error.what() << std::endl;
  }
}

}  // namespace

void serve(std::uint16_t port, std::string_view name, std::string (*route)(const std::string& request),
          std::string_view listen_addr) {
  Socket listener{::socket(AF_INET, SOCK_STREAM, 0)};
  if (listener.get() < 0) {
    throw std::runtime_error("socket failed");
  }
  const int reuse = 1;
  ::setsockopt(listener.get(), SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));

  sockaddr_in address{};
  address.sin_family = AF_INET;
  address.sin_port = htons(port);
  if (::inet_pton(AF_INET, std::string(listen_addr).c_str(), &address.sin_addr) != 1) {
    throw std::runtime_error("invalid listen address");
  }
  if (::bind(listener.get(), reinterpret_cast<sockaddr*>(&address), sizeof(address)) < 0) {
    throw std::runtime_error("bind failed");
  }
  if (::listen(listener.get(), 16) < 0) {
    throw std::runtime_error("listen failed");
  }
  std::cout << name << " listening on " << listen_addr << ':' << port << std::endl;

  while (true) {
    const int accepted = ::accept(listener.get(), nullptr, nullptr);
    if (accepted < 0) {
      throw std::runtime_error("accept failed");
    }
    handle_client(accepted, route);
  }
}
