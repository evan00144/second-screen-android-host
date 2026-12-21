package io.github.evan00144.extendo;

final class ConnectionInfo {
    final String codec;
    final int width;
    final int height;
    final int fps;
    final int bitrate;
    /** "USB" or "Wi-Fi"; set once the transport is known. */
    final String transport;

    ConnectionInfo(String codec, int width, int height, int fps, int bitrate) {
        this(codec, width, height, fps, bitrate, "USB");
    }

    ConnectionInfo(String codec, int width, int height, int fps, int bitrate, String transport) {
        this.codec = codec;
        this.width = width;
        this.height = height;
        this.fps = fps;
        this.bitrate = bitrate;
        this.transport = transport;
    }

    ConnectionInfo over(String transport) {
        return new ConnectionInfo(codec, width, height, fps, bitrate, transport);
    }
}
