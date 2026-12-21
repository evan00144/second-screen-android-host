package io.github.evan00144.extendo;

import java.util.Collections;
import java.util.Set;

final class ConnectionInfo {
    final String codec;
    final int width;
    final int height;
    final int fps;
    final int bitrate;
    /** "USB" or "Wi-Fi"; set once the transport is known. */
    final String transport;
    /** Features both sides listed in the handshake (empty with 0.23 and Windows hosts). */
    final Set<String> features;
    /** The host's name, when known (Wi-Fi pairing); null over USB. */
    final String hostName;

    ConnectionInfo(String codec, int width, int height, int fps, int bitrate, Set<String> features) {
        this(codec, width, height, fps, bitrate, "USB", features, null);
    }

    ConnectionInfo(String codec, int width, int height, int fps, int bitrate, String transport,
            Set<String> features, String hostName) {
        this.codec = codec;
        this.width = width;
        this.height = height;
        this.fps = fps;
        this.bitrate = bitrate;
        this.transport = transport;
        this.features = Collections.unmodifiableSet(features);
        this.hostName = hostName;
    }

    ConnectionInfo over(String transport, String hostName) {
        return new ConnectionInfo(codec, width, height, fps, bitrate, transport, features, hostName);
    }

    boolean has(String feature) {
        return features.contains(feature);
    }
}
