package io.github.evan00144.extendo;

import java.util.ArrayDeque;

/**
 * Hands received access units to the decoder thread without breaking the H.264 reference chain.
 *
 * <p>Frames arrive in bursts over adb (the transport stalls, then delivers several at once).
 * Dropping a P-frame from such a burst makes every following frame undecodable until the next
 * IDR, so a short stall turned into hundreds of milliseconds of frozen video. Instead, frames
 * are queued and decoded in order; the decoder renders only the newest output, so a backlog is
 * caught up without showing stale pictures. Pending frames are discarded only where that is
 * free (a new IDR supersedes everything before it) or when the backlog is so large that waiting
 * for the next IDR is cheaper than decoding it.
 */
final class LatestFrameQueue {
    static final int MAX_PENDING_FRAMES = 30;

    private final ArrayDeque<EncodedFrame> pending = new ArrayDeque<>();
    private long droppedFrames;
    private boolean closed;

    synchronized void offer(EncodedFrame frame) {
        if (closed) {
            return;
        }
        if (frame.randomAccess) {
            // Nothing before an IDR is needed to decode it or anything after it.
            droppedFrames += pending.size();
            pending.clear();
        } else if (pending.size() >= MAX_PENDING_FRAMES) {
            // The decoder is far behind: drop the backlog and resume at the next IDR (the
            // decoder sees the frame-id gap and waits for random access).
            droppedFrames += pending.size() + 1;
            pending.clear();
            return;
        }
        pending.addLast(frame);
        notifyAll();
    }

    synchronized int size() {
        return pending.size();
    }

    synchronized long takeDroppedFrames() {
        long result = droppedFrames;
        droppedFrames = 0;
        return result;
    }

    /** The next frame, or null at once when none is pending. */
    synchronized EncodedFrame poll() {
        if (pending.isEmpty()) {
            return null;
        }
        EncodedFrame frame = pending.removeFirst();
        notifyAll();
        return frame;
    }

    synchronized boolean isClosed() {
        return closed;
    }

    synchronized EncodedFrame take() throws InterruptedException {
        while (pending.isEmpty() && !closed) {
            wait();
        }
        if (pending.isEmpty()) {
            return null;
        }
        EncodedFrame frame = pending.removeFirst();
        notifyAll();
        return frame;
    }

    synchronized void close() {
        closed = true;
        pending.clear();
        notifyAll();
    }
}
