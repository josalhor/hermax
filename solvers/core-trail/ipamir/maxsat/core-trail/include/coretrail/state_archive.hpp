#pragma once

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <deque>
#include <optional>
#include <stdexcept>
#include <string>
#include <type_traits>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

#include "coretrail/state_file.hpp"
#include "coretrail/weight.hpp"

namespace coretrail {

// Binary archives for solver snapshots. StateWriter and StateReader share one
// call syntax, so a single transfer() function describes both directions.
//
// Integers are little-endian with a fixed width per type. "long" and
// "long long" always take 8 bytes, whatever the platform. Unordered containers
// are written in key order: equal states give equal bytes.

struct StateFormatError : std::invalid_argument {
    using std::invalid_argument::invalid_argument;
};

namespace detail {
template <class T>
inline constexpr std::size_t wire_size =
    (std::is_same_v<T, long> || std::is_same_v<T, unsigned long>) ? 8 : sizeof(T);

template <class T> inline constexpr bool is_plain_int = std::is_integral_v<T>;
} // namespace detail

class StateWriter {
  public:
    static constexpr bool loading = false;

    explicit StateWriter(StateFileWriter& file) : file_(file) { out_.reserve(2 * chunk); }

    template <class... T> void operator()(const T&... values) { (put(values), ...); }

    void flush() {
        file_.write(out_.data(), out_.size());
        out_.clear();
    }

  private:
    static constexpr std::size_t chunk = std::size_t{1} << 20;

    template <class T, std::enable_if_t<detail::is_plain_int<T>, int> = 0> void put(T value) {
        constexpr std::size_t n = detail::wire_size<T>;
        // Sign-extend before narrowing to the wire width.
        const auto wide = static_cast<std::uint64_t>(static_cast<std::int64_t>(value));
        char bytes[n];
        for (std::size_t i = 0; i < n; ++i)
            bytes[i] = static_cast<char>((wide >> (8 * i)) & 0xffU);
        out_.append(bytes, n);
        if (out_.size() >= chunk)
            flush();
    }
    template <class T, std::enable_if_t<std::is_enum_v<T>, int> = 0> void put(T value) {
        put(static_cast<std::int32_t>(value));
    }
    void put(float value) {
        std::uint32_t bits;
        std::memcpy(&bits, &value, sizeof bits);
        put(bits);
    }
    void put(double value) {
        std::uint64_t bits;
        std::memcpy(&bits, &value, sizeof bits);
        put(bits);
    }
    void put(const Weight& w) {
        put(w.is_integer());
        if (w.is_integer())
            put(w.as_integer());
        else
            put(w.as_double());
    }
    void put(const std::string& s) {
        put(static_cast<std::uint64_t>(s.size()));
        out_.append(s);
    }
    template <class T> void put(const std::optional<T>& v) {
        put(v.has_value());
        if (v)
            put(*v);
    }
    template <class T> void put(const std::vector<T>& v) { put_sequence(v); }
    template <class T> void put(const std::deque<T>& v) { put_sequence(v); }
    template <class T> void put_sequence(const T& v) {
        put(static_cast<std::uint64_t>(v.size()));
        for (const auto& x : v)
            put(x);
    }
    template <class K, class H> void put(const std::unordered_set<K, H>& s) {
        std::vector<K> keys(s.begin(), s.end());
        std::sort(keys.begin(), keys.end());
        put(keys);
    }
    template <class K, class V, class H> void put(const std::unordered_map<K, V, H>& m) {
        std::vector<const std::pair<const K, V>*> items;
        items.reserve(m.size());
        for (const auto& kv : m)
            items.push_back(&kv);
        std::sort(items.begin(), items.end(),
                  [](const auto* a, const auto* b) { return a->first < b->first; });
        put(static_cast<std::uint64_t>(items.size()));
        for (const auto* kv : items) {
            put(kv->first);
            put(kv->second);
        }
    }

    StateFileWriter& file_;
    std::string out_;
};

class StateReader {
  public:
    static constexpr bool loading = true;

    StateReader(const char* data, std::size_t size) : cur_(data), end_(data + size) {}

    template <class... T> void operator()(T&... values) { (get(values), ...); }

    // Read an element count. Every element takes at least min_bytes, so a
    // damaged count fails here instead of causing a huge allocation.
    std::size_t count(std::size_t min_bytes = 1) {
        std::uint64_t n;
        get(n);
        if (n > remaining() / min_bytes)
            throw StateFormatError("CoreTrail state is truncated or corrupt");
        return static_cast<std::size_t>(n);
    }
    std::size_t remaining() const noexcept { return static_cast<std::size_t>(end_ - cur_); }
    static void require(bool condition) {
        if (!condition)
            throw StateFormatError("CoreTrail state is inconsistent");
    }

  private:
    const char* need(std::size_t n) {
        if (n > remaining())
            throw StateFormatError("CoreTrail state is truncated or corrupt");
        const char* p = cur_;
        cur_ += n;
        return p;
    }
    template <class T, std::enable_if_t<detail::is_plain_int<T>, int> = 0> void get(T& value) {
        constexpr std::size_t n = detail::wire_size<T>;
        const char* p = need(n);
        std::uint64_t wide = 0;
        for (std::size_t i = 0; i < n; ++i)
            wide |= static_cast<std::uint64_t>(static_cast<unsigned char>(p[i])) << (8 * i);
        if constexpr (std::is_same_v<T, bool>) {
            require(wide <= 1);
            value = wide != 0;
        } else {
            value = static_cast<T>(wide);
            // A 64-bit "long" may not fit where long has 32 bits.
            if constexpr (n > sizeof(T))
                require(static_cast<std::uint64_t>(static_cast<std::int64_t>(value)) == wide);
        }
    }
    template <class T, std::enable_if_t<std::is_enum_v<T>, int> = 0> void get(T& value) {
        std::int32_t raw;
        get(raw);
        value = static_cast<T>(raw);
    }
    void get(float& value) {
        std::uint32_t bits;
        get(bits);
        std::memcpy(&value, &bits, sizeof bits);
    }
    void get(double& value) {
        std::uint64_t bits;
        get(bits);
        std::memcpy(&value, &bits, sizeof bits);
    }
    void get(Weight& w) {
        bool integer;
        get(integer);
        if (integer) {
            std::int64_t v;
            get(v);
            w = Weight(v);
        } else {
            double v;
            get(v);
            w = Weight(v);
        }
    }
    void get(std::string& s) {
        const std::size_t n = count();
        s.assign(need(n), n);
    }
    template <class T> void get(std::optional<T>& v) {
        bool present;
        get(present);
        v.reset();
        if (present) {
            T x{};
            get(x);
            v = std::move(x);
        }
    }
    template <class T> void get(std::vector<T>& v) {
        std::size_t n;
        if constexpr (std::is_arithmetic_v<T>) {
            n = count(detail::wire_size<T>);
            v.reserve(n);
        } else {
            n = count();
        }
        get_sequence(v, n);
    }
    template <class T> void get(std::deque<T>& v) { get_sequence(v, count()); }
    template <class T> void get_sequence(T& v, std::size_t n) {
        v.clear();
        for (std::size_t i = 0; i < n; ++i) {
            typename T::value_type x{};
            get(x);
            v.push_back(std::move(x));
        }
    }
    template <class K, class H> void get(std::unordered_set<K, H>& s) {
        std::vector<K> keys;
        get(keys);
        s.clear();
        s.reserve(keys.size());
        for (auto& k : keys)
            require(s.insert(std::move(k)).second);
    }
    template <class K, class V, class H> void get(std::unordered_map<K, V, H>& m) {
        m.clear();
        for (std::size_t n = count(); n > 0; --n) {
            K k{};
            V v{};
            get(k);
            get(v);
            require(m.emplace(std::move(k), std::move(v)).second);
        }
    }

    const char* cur_;
    const char* end_;
};

} // namespace coretrail
