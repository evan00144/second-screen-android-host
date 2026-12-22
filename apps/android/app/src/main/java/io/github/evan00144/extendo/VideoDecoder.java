package io.github.evan00144.extendo;

import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.media.MediaFormat;
import android.util.Log;
import android.os.Build;
import android.view.Surface;

import java.io.IOException;
import java.nio.ByteBuffer;

final class VideoDecoder {
    static final String H264 = "h264";
    static final String H265 = "h265";
    private static final long INPUT_TIMEOUT_US = 5_000L;
    private static final long OUTPUT_POLL_US = 2_000L;
    // Stop waiting for an output after this long: the decoder may have dropped the frame.
    private static final long OUTPUT_WAIT_NANOS = 250_000_000L;
    private static final int MAX_ACCESS_UNIT_BYTES = 16 * 1024 * 1024;
    // While waiting for an IDR, ask again this often (a request or its answer may be lost
    // to a drop on the host side).
    private static final long KEYFRAME_RETRY_NANOS = 300_000_000L;
    private static final int IN_FLIGHT_SLOTS = 32;

    interface KeyframeListener {
        void onKeyframeNeeded();
    }

    private final ConnectionInfo connectionInfo;
    private final Surface surface;
    private final StreamStats stats;
    private final KeyframeListener keyframeListener;
    private final boolean hevc;
    // presentationTimeUs → frame id and queue time, to attribute outputs to frames.
    private final long[] inFlightPts = new long[IN_FLIGHT_SLOTS];
    private final long[] inFlightFrameId = new long[IN_FLIGHT_SLOTS];
    private final long[] inFlightQueuedNanos = new long[IN_FLIGHT_SLOTS];
    private MediaCodec codec;
    private long lastPresentationTimeUs;
    private long lastFrameId = -1L;
    private boolean waitingForRandomAccess;
    private long lastKeyframeRequestNanos;
    private int inFlightNext;
    // Input sequence numbers: everything up to outputSeq has come out of the decoder.
    private final long[] inFlightSeq = new long[IN_FLIGHT_SLOTS];
    private long inputSeq;
    private long outputSeq;
    private long lastInputNanos;

    VideoDecoder(ConnectionInfo connectionInfo, Surface surface, StreamStats stats,
            KeyframeListener keyframeListener) {
        this.connectionInfo = connectionInfo;
        this.surface = surface;
        this.stats = stats;
        this.keyframeListener = keyframeListener;
        this.hevc = H265.equals(connectionInfo.codec);
    }

    /**
     * True if a hardware HEVC decoder handles the host's usual size (1920x1200) at least as fast
     * as the hardware H.264 decoder, capped at 60 fps. Software decoders are too slow for a
     * desktop stream. (MediaTek parts declare ~54 fps at 1920x1200 for both codecs, so a strict
     * "60 fps" check would rule out HEVC for no gain.)
     */
    static boolean hardwareHevcAvailable() {
        double hevc = hardwareRate(MediaFormat.MIMETYPE_VIDEO_HEVC, 1920, 1200);
        double avc = hardwareRate(MediaFormat.MIMETYPE_VIDEO_AVC, 1920, 1200);
        Log.i("ExtendoDecoder", String.format(java.util.Locale.US,
                "hardware decoders at 1920x1200: HEVC %.0f fps, H.264 %.0f fps", hevc, avc));
        return hevc > 0 && hevc >= Math.min(60.0, avc);
    }

    /** Highest declared frame rate of a hardware decoder for the size, 0 if none supports it. */
    private static double hardwareRate(String mime, int width, int height) {
        double best = 0;
        try {
            for (MediaCodecInfo info : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
                if (info.isEncoder() || !info.isHardwareAccelerated()) {
                    continue;
                }
                for (String type : info.getSupportedTypes()) {
                    if (!mime.equalsIgnoreCase(type)) {
                        continue;
                    }
                    MediaCodecInfo.VideoCapabilities video =
                            info.getCapabilitiesForType(type).getVideoCapabilities();
                    if (video != null && video.isSizeSupported(width, height)) {
                        best = Math.max(best, video.getSupportedFrameRatesFor(width, height).getUpper());
                    }
                }
            }
        } catch (RuntimeException e) {
            Log.w("ExtendoDecoder", "cannot list decoders", e);
        }
        return best;
    }

    String codecName() {
        return hevc ? "H.265" : "H.264";
    }

    void start(byte[] firstAccessUnit) throws IOException {
        if (connectionInfo.width <= 0 || connectionInfo.height <= 0) {
            throw new ProtocolException("Host returned invalid video dimensions: "
                    + connectionInfo.width + "x" + connectionInfo.height);
        }
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                surface.setFrameRate(
                        connectionInfo.fps,
                        Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE,
                        0);
            }
            String mime = hevc ? MediaFormat.MIMETYPE_VIDEO_HEVC : MediaFormat.MIMETYPE_VIDEO_AVC;
            codec = MediaCodec.createDecoderByType(mime);
            MediaFormat format = MediaFormat.createVideoFormat(
                    mime,
                    connectionInfo.width,
                    connectionInfo.height);
            format.setInteger(MediaFormat.KEY_FRAME_RATE, connectionInfo.fps);
            format.setInteger(MediaFormat.KEY_OPERATING_RATE, connectionInfo.fps);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                format.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                format.setInteger(MediaFormat.KEY_ALLOW_FRAME_DROP, 1);
            }
            format.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, MAX_ACCESS_UNIT_BYTES);
            if (hevc) {
                // HEVC takes VPS, SPS and PPS together in csd-0.
                byte[] vps = findNalUnit(firstAccessUnit, 32, true);
                byte[] sps = findNalUnit(firstAccessUnit, 33, true);
                byte[] pps = findNalUnit(firstAccessUnit, 34, true);
                if (vps != null && sps != null && pps != null) {
                    ByteBuffer csd = ByteBuffer.allocate(vps.length + sps.length + pps.length);
                    csd.put(vps).put(sps).put(pps).flip();
                    format.setByteBuffer("csd-0", csd);
                }
            } else {
                byte[] sps = findNalUnit(firstAccessUnit, 7, false);
                byte[] pps = findNalUnit(firstAccessUnit, 8, false);
                if (sps != null) {
                    format.setByteBuffer("csd-0", ByteBuffer.wrap(sps));
                }
                if (pps != null) {
                    format.setByteBuffer("csd-1", ByteBuffer.wrap(pps));
                }
            }
            codec.configure(format, surface, null, 0);
            codec.start();
        } catch (Exception e) {
            release();
            throw new IOException("Unable to start " + codecName() + " MediaCodec: "
                    + e.getMessage(), e);
        }
    }

    /** True if the access unit can be decoded without earlier frames (IDR, or HEVC IRAP). */
    static boolean isRandomAccess(byte[] accessUnit, boolean hevc) {
        if (!hevc) {
            return findNalUnit(accessUnit, 5, false) != null;
        }
        // IRAP: BLA 16-18, IDR 19-20, CRA 21. The host never emits leading pictures.
        for (int type = 16; type <= 21; type++) {
            if (findNalUnit(accessUnit, type, true) != null) {
                return true;
            }
        }
        return false;
    }

    static int nalType(byte firstByte, boolean hevc) {
        return hevc ? (firstByte >> 1) & 0x3f : firstByte & 0x1f;
    }

    static byte[] findNalUnit(byte[] accessUnit, int requestedType, boolean hevc) {
        int start = 0;
        while (start + 4 < accessUnit.length) {
            int startCodeLength = 0;
            if (accessUnit[start] == 0 && accessUnit[start + 1] == 0
                    && accessUnit[start + 2] == 1) {
                startCodeLength = 3;
            } else if (accessUnit[start] == 0 && accessUnit[start + 1] == 0
                    && accessUnit[start + 2] == 0 && accessUnit[start + 3] == 1) {
                startCodeLength = 4;
            }
            if (startCodeLength == 0) {
                start++;
                continue;
            }
            int nalStart = start + startCodeLength;
            int next = nalStart;
            while (next + 3 < accessUnit.length
                    && !(accessUnit[next] == 0 && accessUnit[next + 1] == 0
                    && (accessUnit[next + 2] == 1
                    || (accessUnit[next + 2] == 0 && accessUnit[next + 3] == 1)))) {
                next++;
            }
            int nalEnd = next + 3 < accessUnit.length ? next : accessUnit.length;
            if (nalStart < nalEnd && nalType(accessUnit[nalStart], hevc) == requestedType) {
                byte[] nal = new byte[4 + nalEnd - nalStart];
                nal[3] = 1;
                System.arraycopy(accessUnit, nalStart, nal, 4, nalEnd - nalStart);
                return nal;
            }
            start = nalEnd;
        }
        return null;
    }

    boolean decode(EncodedFrame frame) throws IOException {
        if (codec == null) {
            throw new IOException(codecName() + " decoder is not started");
        }
        stats.decoderActivity();
        if (lastFrameId >= 0 && frame.frameId > lastFrameId + 1L) {
            waitForRandomAccess();
        }
        lastFrameId = frame.frameId;
        if (waitingForRandomAccess && !frame.randomAccess) {
            if (System.nanoTime() - lastKeyframeRequestNanos > KEYFRAME_RETRY_NANOS) {
                requestKeyframe();
            }
            return false;
        }
        if (frame.randomAccess) {
            waitingForRandomAccess = false;
        }
        drainOutput(0);
        int inputIndex;
        try {
            inputIndex = codec.dequeueInputBuffer(INPUT_TIMEOUT_US);
        } catch (RuntimeException e) {
            throw new IOException("MediaCodec input dequeue failed: " + e.getMessage(), e);
        }
        if (inputIndex < 0) {
            // Skipping this access unit breaks the reference chain; decoding the following
            // P-frames would smear artefacts until the next IDR, so wait for it instead.
            waitForRandomAccess();
            stats.decoderInputStarved();
            return false;
        }

        ByteBuffer inputBuffer = codec.getInputBuffer(inputIndex);
        if (inputBuffer == null) {
            throw new IOException("MediaCodec returned a null input buffer");
        }
        if (frame.accessUnit.length > inputBuffer.capacity()) {
            throw new IOException(codecName() + " access unit is " + frame.accessUnit.length
                    + " bytes; decoder input capacity is " + inputBuffer.capacity());
        }
        inputBuffer.clear();
        inputBuffer.put(frame.accessUnit);
        try {
            long nowUs = System.nanoTime() / 1_000L;
            long presentationTimeUs = Math.max(lastPresentationTimeUs + 1L, nowUs);
            int slot = inFlightNext;
            inFlightNext = (inFlightNext + 1) % IN_FLIGHT_SLOTS;
            inFlightPts[slot] = presentationTimeUs;
            inFlightFrameId[slot] = frame.frameId;
            inFlightQueuedNanos[slot] = System.nanoTime();
            inFlightSeq[slot] = ++inputSeq;
            lastInputNanos = inFlightQueuedNanos[slot];
            codec.queueInputBuffer(inputIndex, 0, frame.accessUnit.length, presentationTimeUs, 0);
            lastPresentationTimeUs = presentationTimeUs;
            stats.frameSubmitted(Math.max(0L, System.nanoTime() - frame.receivedNanos));
        } catch (RuntimeException e) {
            throw new IOException("MediaCodec input queue failed: " + e.getMessage(), e);
        }
        drainOutput(INPUT_TIMEOUT_US);
        return true;
    }

    private void waitForRandomAccess() {
        if (!waitingForRandomAccess) {
            waitingForRandomAccess = true;
            requestKeyframe();
        }
    }

    private void requestKeyframe() {
        lastKeyframeRequestNanos = System.nanoTime();
        if (keyframeListener != null) {
            keyframeListener.onKeyframeNeeded();
        }
    }

    private void drainOutput(long firstPollTimeoutUs) throws IOException {
        MediaCodec.BufferInfo bufferInfo = new MediaCodec.BufferInfo();
        int pendingOutputIndex = -1;
        long pendingPts = -1L;
        boolean firstPoll = true;
        while (true) {
            final int outputIndex;
            try {
                outputIndex = codec.dequeueOutputBuffer(
                        bufferInfo,
                        firstPoll ? firstPollTimeoutUs : 0);
                firstPoll = false;
            } catch (RuntimeException e) {
                throw new IOException("MediaCodec output dequeue failed: " + e.getMessage(), e);
            }
            if (outputIndex == MediaCodec.INFO_TRY_AGAIN_LATER) {
                break;
            }
            if (outputIndex == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                continue;
            }
            if (outputIndex == MediaCodec.INFO_OUTPUT_BUFFERS_CHANGED) {
                continue;
            }
            if (outputIndex >= 0) {
                if (pendingOutputIndex >= 0) {
                    try {
                        codec.releaseOutputBuffer(pendingOutputIndex, false);
                    } catch (RuntimeException e) {
                        throw new IOException("MediaCodec stale output release failed: "
                                + e.getMessage(), e);
                    }
                    stats.frameDecoded();
                    stats.frameSkipped(decodeNanos(pendingPts));
                }
                pendingOutputIndex = outputIndex;
                pendingPts = bufferInfo.presentationTimeUs;
            }
        }
        if (pendingOutputIndex >= 0) {
            try {
                codec.releaseOutputBuffer(pendingOutputIndex, true);
            } catch (RuntimeException e) {
                throw new IOException("MediaCodec output release failed: " + e.getMessage(), e);
            }
            stats.frameDecoded();
            int slot = inFlightSlot(pendingPts);
            long frameId = slot >= 0 ? inFlightFrameId[slot] : lastFrameId;
            stats.frameRendered(frameId, decodeNanos(pendingPts));
        }
    }

    private long decodeNanos(long pts) {
        if (pts < 0) {
            return -1L;
        }
        int slot = inFlightSlot(pts);
        if (slot >= 0) {
            outputSeq = Math.max(outputSeq, inFlightSeq[slot]);
        }
        return slot >= 0 ? System.nanoTime() - inFlightQueuedNanos[slot] : -1L;
    }

    private int inFlightSlot(long pts) {
        for (int i = 0; i < IN_FLIGHT_SLOTS; i++) {
            if (inFlightPts[i] == pts && pts > 0) {
                return i;
            }
        }
        return -1;
    }

    /** True while a submitted frame has not come out of the decoder yet. */
    boolean awaitingOutput() {
        return codec != null && outputSeq < inputSeq
                && System.nanoTime() - lastInputNanos < OUTPUT_WAIT_NANOS;
    }

    /** Waits briefly for decoded output and renders the newest. */
    void pollOutput() throws IOException {
        drainOutput(OUTPUT_POLL_US);
    }

    void release() {
        if (codec == null) {
            return;
        }
        try {
            codec.stop();
        } catch (RuntimeException ignored) {
            // The decoder may already have failed or been stopped by the platform.
        }
        try {
            codec.release();
        } catch (RuntimeException ignored) {
            // Resource cleanup must remain best effort during lifecycle teardown.
        }
        codec = null;
    }
}
