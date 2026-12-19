#pragma once

namespace extendo {

// Must hold a whole keyframe (~100+ KB): with a smaller buffer (32 KiB) every IDR
// blocks send() across adb round trips and causes periodic stutter. Matches Linux host.
inline constexpr int kClientSendBufferBytes = 256 * 1024;
inline constexpr int kClientSendTimeoutMs = 2000;

} // namespace extendo
