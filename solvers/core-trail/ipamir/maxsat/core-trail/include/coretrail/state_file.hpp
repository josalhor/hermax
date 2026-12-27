#pragma once

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <string>

namespace coretrail {

// Native path type: UTF-16 on Windows, bytes elsewhere.
#ifdef _WIN32
using StatePath = std::wstring;
#else
using StatePath = std::string;
#endif

std::uint32_t crc32(std::uint32_t crc, const char* data, std::size_t size) noexcept;

// Writes "<payload><CRC-32 of the payload>" to a temporary file next to the
// target. commit() replaces the target; without it the target is untouched and
// the temporary file is removed. I/O failures throw std::system_error.
class StateFileWriter {
  public:
    explicit StateFileWriter(StatePath target);
    ~StateFileWriter();
    StateFileWriter(const StateFileWriter&) = delete;
    StateFileWriter& operator=(const StateFileWriter&) = delete;

    void write(const char* data, std::size_t size);
    void commit();

  private:
    void write_raw(const char* data, std::size_t size);

    StatePath target_;
    StatePath temporary_;
    std::FILE* file_{nullptr};
    std::uint32_t crc_{0};
};

// Reads a file and removes the checksum after verifying it. Throws
// std::system_error on I/O failure and StateFormatError on a mismatch.
std::string read_state_file(const StatePath& path);

} // namespace coretrail
