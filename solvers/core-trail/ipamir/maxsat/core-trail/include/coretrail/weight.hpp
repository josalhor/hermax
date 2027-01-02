#pragma once

#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <limits>
#include <memory>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace coretrail {

// an integer of arbitrary size
class BigInt {
  public:
    explicit BigInt(std::int64_t v = 0) : neg(v < 0) {
        for (std::uint64_t u = neg ? 0 - std::uint64_t(v) : std::uint64_t(v); u; u /= base)
            mag.push_back(std::uint32_t(u % base));
    }
    BigInt(const std::string& digits, bool neg) : neg(neg) {
        for (std::size_t end = digits.size(); end > 0; end -= std::min<std::size_t>(end, 9)) {
            const std::size_t beg = end - std::min<std::size_t>(end, 9);
            mag.push_back(std::uint32_t(std::stoul(digits.substr(beg, end - beg))));
        }
        trim();
    }

    BigInt operator-() const {
        BigInt res(*this);
        res.neg = !neg && !mag.empty();
        return res;
    }
    BigInt operator+(const BigInt& b) const {
        if (neg == b.neg)
            return BigInt(add(mag, b.mag), neg);
        if (cmp(mag, b.mag) >= 0)
            return BigInt(sub(mag, b.mag), neg);
        return BigInt(sub(b.mag, mag), b.neg);
    }
    BigInt operator*(const BigInt& b) const {
        std::vector<std::uint32_t> res(mag.size() + b.mag.size(), 0);
        for (std::size_t i = 0; i < mag.size(); ++i) {
            std::uint64_t carry = 0;
            for (std::size_t j = 0; j < b.mag.size() || carry; ++j) {
                carry += res[i + j];
                if (j < b.mag.size())
                    carry += std::uint64_t(mag[i]) * b.mag[j];
                res[i + j] = std::uint32_t(carry % base);
                carry /= base;
            }
        }
        return BigInt(std::move(res), neg != b.neg);
    }
    bool operator==(const BigInt& b) const { return neg == b.neg && mag == b.mag; }
    bool operator<(const BigInt& b) const {
        if (neg != b.neg)
            return neg;
        return neg ? cmp(b.mag, mag) < 0 : cmp(mag, b.mag) < 0;
    }

    // multiply by a power of 10
    void scale(unsigned exp) {
        std::uint64_t mult = 1, carry = 0;
        for (unsigned i = 0; i < exp % 9; ++i)
            mult *= 10;
        for (std::uint32_t& d : mag) {
            carry += d * mult;
            d = std::uint32_t(carry % base);
            carry /= base;
        }
        if (carry)
            mag.push_back(std::uint32_t(carry));
        if (!mag.empty())
            mag.insert(mag.begin(), exp / 9, 0);
    }
    // divide by 10 unless there is a remainder
    bool shrink() {
        if (!mag.empty() && mag[0] % 10)
            return false;
        std::uint64_t rem = 0;
        for (std::size_t i = mag.size(); i-- > 0;) {
            rem = rem * base + mag[i];
            mag[i] = std::uint32_t(rem / 10);
            rem %= 10;
        }
        trim();
        return true;
    }

    bool to_int64(std::int64_t& v) const {
        const std::uint64_t lim = std::uint64_t(std::numeric_limits<std::int64_t>::max()) + neg;
        std::uint64_t u = 0;
        for (std::size_t i = mag.size(); i-- > 0;) {
            if (u > (lim - mag[i]) / base)
                return false;
            u = u * base + mag[i];
        }
        v = neg ? -std::int64_t(u - (u > 0)) - (u > 0) : std::int64_t(u);
        return true;
    }
    double to_double(int exp) const {
        // the leading digits are sufficient
        const std::size_t n = mag.size(), skip = n > 3 ? n - 3 : 0;
        double res = 0;
        for (std::size_t i = n; i-- > skip;)
            res = res * base + mag[i];
        res *= std::pow(10.0, double(skip) * 9 + exp);
        return neg ? -res : res;
    }
    std::string to_string() const {
        std::string res = mag.empty() ? "0" : std::to_string(mag.back());
        for (std::size_t i = mag.size(); i-- > 1;) {
            const std::string d = std::to_string(mag[i - 1]);
            res += std::string(9 - d.size(), '0') + d;
        }
        return neg ? "-" + res : res;
    }
    std::size_t hash() const {
        std::size_t seed = neg;
        for (std::uint32_t d : mag)
            seed = seed * 31 + d;
        return seed;
    }

  private:
    static const std::uint32_t base = 1000000000;

    BigInt(std::vector<std::uint32_t>&& m, bool n) : mag(std::move(m)), neg(n) { trim(); }
    void trim() {
        while (!mag.empty() && mag.back() == 0)
            mag.pop_back();
        neg = neg && !mag.empty();
    }
    static int cmp(const std::vector<std::uint32_t>& a, const std::vector<std::uint32_t>& b) {
        if (a.size() != b.size())
            return a.size() < b.size() ? -1 : 1;
        for (std::size_t i = a.size(); i-- > 0;)
            if (a[i] != b[i])
                return a[i] < b[i] ? -1 : 1;
        return 0;
    }
    static std::vector<std::uint32_t> add(std::vector<std::uint32_t> a,
                                          const std::vector<std::uint32_t>& b) {
        a.resize(std::max(a.size(), b.size()) + 1, 0);
        std::uint32_t carry = 0;
        for (std::size_t i = 0; i < a.size(); ++i) {
            carry += a[i] + (i < b.size() ? b[i] : 0);
            a[i] = carry % base;
            carry /= base;
        }
        return a;
    }
    static std::vector<std::uint32_t> sub(std::vector<std::uint32_t> a,
                                          const std::vector<std::uint32_t>& b) {
        std::uint32_t borrow = 0;
        for (std::size_t i = 0; i < a.size(); ++i) {
            const std::uint32_t d = borrow + (i < b.size() ? b[i] : 0);
            borrow = a[i] < d;
            a[i] += borrow * base - d;
        }
        return a;
    }

    std::vector<std::uint32_t> mag; // starting from the least significant digits
    bool neg;
};

// An exact decimal number num / 10^dec, where dec is as small as possible.
// The number is stored in big only if num does not fit into 64 bits.
class Weight {
  public:
    Weight(std::int64_t v = 0) : num(v), dec(0) {}
    Weight(const Weight& w) : num(w.num), dec(w.dec), big(w.big ? new BigInt(*w.big) : nullptr) {}
    Weight(Weight&&) = default;
    Weight& operator=(const Weight& w) { return *this = Weight(w); }
    Weight& operator=(Weight&&) = default;

    // parse an integer or a decimal number, e.g. 12, 0.5, or 1E-9
    static Weight parse(const std::string& str) {
        std::size_t pos = str[0] == '-' || str[0] == '+';
        std::string digits;
        std::int64_t exp = 0;
        bool point = false;

        for (; pos < str.size(); ++pos)
            if (str[pos] >= '0' && str[pos] <= '9') {
                digits += str[pos];
                exp -= point;
            } else if (str[pos] == '.' && !point) {
                point = true;
            } else {
                break;
            }

        if (digits.empty())
            throw std::invalid_argument("invalid weight: " + str);

        if (pos < str.size()) {
            const std::string tail = str.substr(pos + 1);
            const std::size_t beg = !tail.empty() && (tail[0] == '-' || tail[0] == '+');
            if ((str[pos] != 'e' && str[pos] != 'E') || beg == tail.size() ||
                tail.find_first_not_of("0123456789", beg) != std::string::npos)
                throw std::invalid_argument("invalid weight: " + str);
            if (tail.size() > 9)
                throw std::overflow_error("too large exponent of a weight");
            exp += std::stol(tail);
        }

        BigInt res(digits, str[0] == '-');
        if (res == BigInt())
            return Weight();
        if (std::abs(exp) > max_exp)
            throw std::overflow_error("too large exponent of a weight");
        if (exp > 0)
            res.scale(unsigned(exp));
        return Weight(std::move(res), exp < 0 ? unsigned(-exp) : 0);
    }

    bool is_int64() const { return !big && !dec; }
    bool is_integer() const { return !dec; }
    std::int64_t as_int64() const { return num; }
    // an approximation to be used by heuristics only
    double as_double() const {
        if (is_int64())
            return double(num);
        return to_big(dec).to_double(-int(dec));
    }
    std::string to_string() const {
        const std::string res = big ? big->to_string() : std::to_string(num);
        return dec ? res + "E-" + std::to_string(dec) : res;
    }
    std::size_t hash() const { return (big ? big->hash() : std::hash<std::int64_t>()(num)) + dec; }

    Weight operator-() const { return Weight() - *this; }
    friend Weight operator+(const Weight& a, const Weight& b) {
        std::int64_t x, y;
        if (align(a, b, x, y) && !(y > 0 ? x > max64 - y : x < min64 - y))
            return Weight(x + y, std::max(a.dec, b.dec));
        const unsigned d = std::max(a.dec, b.dec);
        return Weight(a.to_big(d) + b.to_big(d), d);
    }
    friend Weight operator-(const Weight& a, const Weight& b) {
        std::int64_t x, y;
        if (align(a, b, x, y) && !(y > 0 ? x < min64 + y : x > max64 + y))
            return Weight(x - y, std::max(a.dec, b.dec));
        const unsigned d = std::max(a.dec, b.dec);
        return Weight(a.to_big(d) + -b.to_big(d), d);
    }
    friend Weight operator*(const Weight& a, std::int64_t b) {
        std::int64_t res;
        if (!a.big && mul64(a.num, b, res))
            return Weight(res, a.dec);
        return Weight(a.to_big(a.dec) * BigInt(b), a.dec);
    }
    Weight& operator+=(const Weight& b) { return *this = *this + b; }
    Weight& operator-=(const Weight& b) { return *this = *this - b; }

    friend bool operator==(const Weight& a, const Weight& b) {
        if (a.dec != b.dec || !a.big != !b.big)
            return false;
        return a.big ? *a.big == *b.big : a.num == b.num;
    }
    friend bool operator<(const Weight& a, const Weight& b) {
        std::int64_t x, y;
        if (align(a, b, x, y))
            return x < y;
        const unsigned d = std::max(a.dec, b.dec);
        return a.to_big(d) < b.to_big(d);
    }
    friend bool operator!=(const Weight& a, const Weight& b) { return !(a == b); }
    friend bool operator>(const Weight& a, const Weight& b) { return b < a; }
    friend bool operator<=(const Weight& a, const Weight& b) { return !(b < a); }
    friend bool operator>=(const Weight& a, const Weight& b) { return !(a < b); }

  private:
    static const std::int64_t min64 = INT64_MIN, max64 = INT64_MAX;
    static const std::int64_t max_exp = 100000;

    Weight(std::int64_t v, unsigned d) : num(v), dec(d) {
        for (; dec && num % 10 == 0; --dec)
            num /= 10;
    }
    Weight(BigInt&& v, unsigned d) : num(0), dec(d) {
        while (dec && v.shrink())
            --dec;
        if (!v.to_int64(num))
            big.reset(new BigInt(std::move(v)));
    }

    BigInt to_big(unsigned d) const {
        BigInt res = big ? *big : BigInt(num);
        res.scale(d - dec);
        return res;
    }
    static bool mul64(std::int64_t a, std::int64_t b, std::int64_t& res) {
        const std::int64_t lim = std::int64_t(1) << 31;
        if ((a >= lim || a <= -lim || b >= lim || b <= -lim) && a != 0 && b != 0) {
            if (a == min64 || b == min64 || std::abs(a) > max64 / std::abs(b))
                return false;
        }
        res = a * b;
        return true;
    }
    // represent two numbers with the same number of decimal places
    static bool align(const Weight& a, const Weight& b, std::int64_t& x, std::int64_t& y) {
        if (a.big || b.big)
            return false;
        x = a.num;
        y = b.num;
        if (a.dec == b.dec)
            return true;

        unsigned diff = a.dec < b.dec ? b.dec - a.dec : a.dec - b.dec;
        std::int64_t& v = a.dec < b.dec ? x : y;
        if (diff > 18)
            return false;
        std::int64_t mult = 1;
        while (diff--)
            mult *= 10;
        return mul64(v, mult, v);
    }

    std::int64_t num;
    unsigned dec;
    std::unique_ptr<BigInt> big;
};

} // namespace coretrail

namespace std {
template <> struct hash<coretrail::Weight> {
    std::size_t operator()(const coretrail::Weight& w) const { return w.hash(); }
};
} // namespace std
