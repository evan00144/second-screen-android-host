package io.github.evan00144.extendo;

import android.os.SystemClock;
import android.util.Log;

import java.io.IOException;
import java.io.OutputStream;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.ArrayList;
import java.util.List;

/**
 * Client → host control packets (touch, pointer, keyframe requests, receiver reports).
 *
 * <p>One writer thread owns the socket's output side, so a TLS socket is never written from two
 * threads and the UI thread never blocks on the network. Moves of the same finger or pointer
 * that pile up while a write is in progress are merged into the newest position.
 */
final class ControlChannel {
    private static final String TAG = "ExtendoControl";
    static final int MAGIC = 0x31565353;
    static final int CONTROL_LENGTH_FLAG = 0x80000000;
    static final int HEADER_BYTES = 24;

    static final int TOUCH = 16;
    static final int POINTER = 17;
    static final int KEYFRAME_REQUEST = 32;
    static final int RECEIVER_REPORT = 33;

    static final int TOUCH_DOWN = 0;
    static final int TOUCH_MOVE = 1;
    static final int TOUCH_UP = 2;
    static final int TOUCH_CANCEL = 3;

    static final int POINTER_MOVE = 0;
    static final int POINTER_BUTTON = 1;
    static final int POINTER_SCROLL = 2;
    static final int BUTTON_LEFT = 1;
    static final int BUTTON_MIDDLE = 2;
    static final int BUTTON_RIGHT = 3;

    // Far more than a burst of touch events; past this the host is not reading at all.
    private static final int MAX_PENDING = 512;
    private static final long KEYFRAME_REQUEST_INTERVAL_NANOS = 100_000_000L;
    private static final int NO_KEY = -1;
    private static final int POINTER_KEY = 100;

    private static final class Pending {
        final int key; // touch slot or POINTER_KEY for mergeable moves, NO_KEY otherwise
        byte[] packet;

        Pending(int key, byte[] packet) {
            this.key = key;
            this.packet = packet;
        }
    }

    private final OutputStream output;
    private final Object lock = new Object();
    private final List<Pending> pending = new ArrayList<>();
    private final Thread writer;
    private long lastKeyframeRequestNanos;
    private boolean closed;

    ControlChannel(OutputStream output) {
        this.output = output;
        writer = new Thread(this::writeLoop, "extendo-control");
        writer.setDaemon(true);
        writer.start();
    }

    void touch(int action, int slot, float x, float y) {
        ByteBuffer body = body(TOUCH, 12);
        body.put((byte) action).put((byte) slot).putShort((short) 0).putFloat(x).putFloat(y);
        enqueue(action == TOUCH_MOVE ? slot : NO_KEY, body);
    }

    void pointer(int kind, int button, boolean pressed, float x, float y, float scrollX, float scrollY) {
        ByteBuffer body = body(POINTER, 20);
        body.put((byte) kind).put((byte) button).put((byte) (pressed ? 1 : 0)).put((byte) 0)
                .putFloat(x).putFloat(y).putFloat(scrollX).putFloat(scrollY);
        enqueue(kind == POINTER_MOVE ? POINTER_KEY : NO_KEY, body);
    }

    /** Asks for an IDR; repeated calls within 100 ms are folded into one. */
    void requestKeyframe() {
        long now = System.nanoTime();
        synchronized (lock) {
            if (lastKeyframeRequestNanos != 0
                    && now - lastKeyframeRequestNanos < KEYFRAME_REQUEST_INTERVAL_NANOS) {
                return;
            }
            lastKeyframeRequestNanos = now;
        }
        enqueue(NO_KEY, body(KEYFRAME_REQUEST, 0));
    }

    void report(StreamStats.Report report) {
        ByteBuffer body = body(RECEIVER_REPORT, 40);
        body.putLong(report.lastReceivedId).putLong(report.lastRenderedId)
                .putInt(report.received).putInt(report.rendered).putInt(report.dropped)
                .putInt(report.queueDepth).putInt(report.decodeP50Us).putInt(report.decodeMaxUs);
        enqueue(NO_KEY, body);
    }

    void close() {
        synchronized (lock) {
            closed = true;
            pending.clear();
            lock.notifyAll();
        }
        writer.interrupt();
    }

    /** A control packet with its header filled in, positioned at the start of the body. */
    static ByteBuffer body(int type, int bodyBytes) {
        ByteBuffer packet = ByteBuffer.allocate(HEADER_BYTES + 4 + bodyBytes)
                .order(ByteOrder.LITTLE_ENDIAN);
        packet.putInt(MAGIC)
                .putInt(CONTROL_LENGTH_FLAG | (4 + bodyBytes))
                .putLong(0L)
                .putLong(SystemClock.elapsedRealtimeNanos() / 1_000L)
                .putInt(type);
        return packet;
    }

    private void enqueue(int key, ByteBuffer packet) {
        byte[] bytes = packet.array();
        synchronized (lock) {
            if (closed) {
                return;
            }
            if (key != NO_KEY) {
                // Replace the newest queued move of the same finger, unless a down/up for it
                // was queued after that move (merging across it would reorder the gesture).
                for (int i = pending.size() - 1; i >= 0; i--) {
                    Pending item = pending.get(i);
                    if (item.key == key) {
                        item.packet = bytes;
                        return;
                    }
                    if (sameTarget(item.packet, key)) {
                        break;
                    }
                }
            }
            if (pending.size() >= MAX_PENDING) {
                if (key != NO_KEY) {
                    return;
                }
                pending.remove(0);
            }
            pending.add(new Pending(key, bytes));
            lock.notifyAll();
        }
    }

    /** True for a non-mergeable packet about the same finger (touch) or the pointer. */
    private static boolean sameTarget(byte[] packet, int key) {
        int type = (packet[HEADER_BYTES] & 0xff) | (packet[HEADER_BYTES + 1] & 0xff) << 8;
        if (key == POINTER_KEY) {
            return type == POINTER;
        }
        if (type != TOUCH) {
            return false;
        }
        int action = packet[HEADER_BYTES + 4];
        int slot = packet[HEADER_BYTES + 5];
        return action == TOUCH_CANCEL || slot == key;
    }

    private void writeLoop() {
        byte[] buffer = new byte[16 * 1024];
        try {
            while (true) {
                int length = 0;
                synchronized (lock) {
                    while (pending.isEmpty() && !closed) {
                        lock.wait();
                    }
                    if (closed) {
                        return;
                    }
                    // Everything queued goes out in one write (one TLS record, one segment).
                    int count = 0;
                    for (Pending item : pending) {
                        if (length + item.packet.length > buffer.length) {
                            break;
                        }
                        System.arraycopy(item.packet, 0, buffer, length, item.packet.length);
                        length += item.packet.length;
                        count++;
                    }
                    pending.subList(0, count).clear();
                }
                output.write(buffer, 0, length);
                output.flush();
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } catch (IOException e) {
            // The reader sees the same broken socket and ends the stream.
            Log.d(TAG, "control write failed: " + e.getMessage());
        }
    }
}
