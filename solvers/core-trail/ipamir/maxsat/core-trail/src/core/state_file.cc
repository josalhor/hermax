#include "coretrail/state_file.hpp"

#include <array>
#include <cerrno>
#include <system_error>

#include "coretrail/state_archive.hpp"

#include <fcntl.h>
#include <sys/stat.h>
#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <io.h>
#include <process.h>
#include <windows.h>
#else
#include <unistd.h>
#endif

namespace coretrail {

namespace {

[[noreturn]] void fail(const char* what) {
    throw std::system_error(errno ? errno : EIO, std::generic_category(), what);
}

// Create a file that does not exist yet, with the user's default permissions.
int open_exclusive(const StatePath& path) {
#ifdef _WIN32
    return _wopen(path.c_str(), _O_CREAT | _O_EXCL | _O_WRONLY | _O_BINARY | _O_NOINHERIT,
                  _S_IREAD | _S_IWRITE);
#else
    return ::open(path.c_str(), O_CREAT | O_EXCL | O_WRONLY | O_CLOEXEC, 0666);
#endif
}

std::FILE* stream_from(int fd) {
#ifdef _WIN32
    return _fdopen(fd, "wb");
#else
    return ::fdopen(fd, "wb");
#endif
}

void close_descriptor(int fd) {
#ifdef _WIN32
    _close(fd);
#else
    ::close(fd);
#endif
}

void remove_file(const StatePath& path) noexcept {
#ifdef _WIN32
    _wunlink(path.c_str());
#else
    ::unlink(path.c_str());
#endif
}

StatePath temporary_name(const StatePath& target, int attempt) {
#ifdef _WIN32
    return target + L"." + std::to_wstring(_getpid()) + L"-" + std::to_wstring(attempt) + L".tmp";
#else
    return target + "." + std::to_string(::getpid()) + "-" + std::to_string(attempt) + ".tmp";
#endif
}

struct FileCloser {
    std::FILE* file;
    ~FileCloser() { std::fclose(file); }
};

} // namespace

std::uint32_t crc32(std::uint32_t crc, const char* data, std::size_t size) noexcept {
    static const auto table = [] {
        std::array<std::uint32_t, 256> t{};
        for (std::uint32_t i = 0; i < 256; ++i) {
            std::uint32_t c = i;
            for (int k = 0; k < 8; ++k)
                c = (c >> 1) ^ ((c & 1U) ? 0xedb88320U : 0U);
            t[i] = c;
        }
        return t;
    }();
    crc = ~crc;
    for (std::size_t i = 0; i < size; ++i)
        crc = table[(crc ^ static_cast<unsigned char>(data[i])) & 0xffU] ^ (crc >> 8);
    return ~crc;
}

StateFileWriter::StateFileWriter(StatePath target) : target_(std::move(target)) {
    int fd = -1;
    for (int attempt = 0; attempt < 100; ++attempt) {
        temporary_ = temporary_name(target_, attempt);
        fd = open_exclusive(temporary_);
        if (fd >= 0 || errno != EEXIST)
            break;
    }
    if (fd < 0)
        fail("cannot create state file");
    file_ = stream_from(fd);
    if (file_ == nullptr) {
        const int error = errno;
        close_descriptor(fd);
        remove_file(temporary_);
        errno = error;
        fail("cannot create state file");
    }
}

StateFileWriter::~StateFileWriter() {
    if (file_ != nullptr)
        std::fclose(file_);
    if (!temporary_.empty())
        remove_file(temporary_);
}

void StateFileWriter::write_raw(const char* data, std::size_t size) {
    errno = 0;
    if (std::fwrite(data, 1, size, file_) != size)
        fail("cannot write state file");
}

void StateFileWriter::write(const char* data, std::size_t size) {
    crc_ = crc32(crc_, data, size);
    write_raw(data, size);
}

void StateFileWriter::commit() {
    char trailer[4];
    for (int i = 0; i < 4; ++i)
        trailer[i] = static_cast<char>((crc_ >> (8 * i)) & 0xffU);
    write_raw(trailer, sizeof trailer);

    // The data must be on disk before it replaces the previous file.
    errno = 0;
#ifdef _WIN32
    const bool synced = std::fflush(file_) == 0 && _commit(_fileno(file_)) == 0;
#else
    const bool synced = std::fflush(file_) == 0 && ::fsync(::fileno(file_)) == 0;
#endif
    if (!synced)
        fail("cannot write state file");
    std::FILE* file = file_;
    file_ = nullptr;
    if (std::fclose(file) != 0)
        fail("cannot write state file");

#ifdef _WIN32
    if (!MoveFileExW(temporary_.c_str(), target_.c_str(),
                     MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH))
        throw std::system_error(static_cast<int>(GetLastError()), std::system_category(),
                                "cannot replace state file");
#else
    if (std::rename(temporary_.c_str(), target_.c_str()) != 0)
        fail("cannot replace state file");
#endif
    temporary_.clear();
}

std::string read_state_file(const StatePath& path) {
    errno = 0;
#ifdef _WIN32
    std::FILE* file = _wfopen(path.c_str(), L"rb");
#else
    std::FILE* file = std::fopen(path.c_str(), "rb");
#endif
    if (file == nullptr)
        fail("cannot open state file");
    const FileCloser closer{file};
    std::string data;
    std::string chunk(std::size_t{1} << 20, '\0');
    while (true) {
        errno = 0;
        const std::size_t n = std::fread(&chunk[0], 1, chunk.size(), file);
        data.append(chunk, 0, n);
        if (n < chunk.size()) {
            if (std::ferror(file))
                fail("cannot read state file");
            break;
        }
    }

    std::uint32_t stored = 0;
    const std::size_t size = data.size() < 4 ? 0 : data.size() - 4;
    if (data.size() >= 4)
        for (int i = 0; i < 4; ++i)
            stored |= static_cast<std::uint32_t>(static_cast<unsigned char>(data[size + i]))
                      << (8 * i);
    if (data.size() < 4 || crc32(0, data.data(), size) != stored)
        throw StateFormatError("not a CoreTrail state file, or it is damaged");
    data.resize(size);
    return data;
}

} // namespace coretrail
