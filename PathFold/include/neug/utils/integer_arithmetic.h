/**
 * Copyright 2026 The PathFold Authors.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
#pragma once

#include <bit>
#include <cstdint>
#include <type_traits>

namespace neug::numeric {

// Runtime integer arithmetic is modulo 2^width. Perform the operation in an
// unsigned type, then preserve its bits instead of invoking signed-overflow UB
// or relying on an out-of-range unsigned-to-signed conversion. Widen small
// integers first so that integral promotion cannot overflow a signed int.
template <typename T>
inline constexpr bool isWrappingInteger =
    std::is_integral_v<T> && !std::is_same_v<T, bool> && sizeof(T) <= 8;

template <typename T>
constexpr T fromIntegerBits(uint64_t value) {
  using U = std::make_unsigned_t<T>;
  const U bits = static_cast<U>(value);
  if constexpr (std::is_signed_v<T>) {
    return std::bit_cast<T>(bits);
  } else {
    return bits;
  }
}

template <typename T>
constexpr T wrapAdd(T left, T right) {
  if constexpr (isWrappingInteger<T>) {
    using U = std::make_unsigned_t<T>;
    return fromIntegerBits<T>(static_cast<uint64_t>(static_cast<U>(left)) +
                              static_cast<uint64_t>(static_cast<U>(right)));
  } else {
    return left + right;
  }
}

template <typename T>
constexpr T wrapSub(T left, T right) {
  if constexpr (isWrappingInteger<T>) {
    using U = std::make_unsigned_t<T>;
    return fromIntegerBits<T>(static_cast<uint64_t>(static_cast<U>(left)) -
                              static_cast<uint64_t>(static_cast<U>(right)));
  } else {
    return left - right;
  }
}

template <typename T>
constexpr T wrapMul(T left, T right) {
  if constexpr (isWrappingInteger<T>) {
    using U = std::make_unsigned_t<T>;
    return fromIntegerBits<T>(static_cast<uint64_t>(static_cast<U>(left)) *
                              static_cast<uint64_t>(static_cast<U>(right)));
  } else {
    return left * right;
  }
}

}  // namespace neug::numeric
