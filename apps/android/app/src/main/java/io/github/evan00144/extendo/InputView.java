package io.github.evan00144.extendo;

import android.content.Context;
import android.view.MotionEvent;
import android.view.View;

/**
 * Turns touch, stylus and mouse events into control packets.
 *
 * <p>The view sits inside {@link AspectFitLayout}, so its bounds are exactly the video picture:
 * touches that start in the letterbox bars never reach it, and coordinates are normalised to
 * the picture (0–1) without knowing the host's scale. Fingers map to touch slots 0–9; a stylus
 * and a mouse drive the host's pointer (stylus contact = left button, barrel button = right).
 */
final class InputView extends View {
    interface ChannelSource {
        /** The channel to send to, or null when input is unavailable or turned off. */
        ControlChannel channel();
    }

    static final int MAX_SLOTS = 10;

    private final ChannelSource source;
    // Android pointer id → slot, -1 when the pointer is not a tracked finger.
    private final int[] slotOfPointer = new int[64];
    private final boolean[] slotActive = new boolean[MAX_SLOTS];
    private ControlChannel lastChannel;
    private int stylusButton; // 0 when the stylus is not touching
    private int mouseButtons; // MotionEvent BUTTON_* bits last sent

    InputView(Context context, ChannelSource source) {
        super(context);
        this.source = source;
        resetState();
        setFocusable(false);
    }

    @Override
    public boolean onTouchEvent(MotionEvent event) {
        ControlChannel channel = currentChannel();
        if (channel == null) {
            return true;
        }
        int action = event.getActionMasked();
        if (action == MotionEvent.ACTION_CANCEL) {
            releaseAll(channel);
            return true;
        }
        int index = event.getActionIndex();
        int tool = event.getToolType(index);
        if (tool == MotionEvent.TOOL_TYPE_MOUSE) {
            mouse(channel, event, touchButtons(event, action));
            return true;
        }
        if (tool == MotionEvent.TOOL_TYPE_STYLUS) {
            stylus(channel, event, action, index);
            return true;
        }
        fingers(channel, event, action, index);
        return true;
    }

    @Override
    public boolean onHoverEvent(MotionEvent event) {
        ControlChannel channel = currentChannel();
        if (channel == null) {
            return true;
        }
        int action = event.getActionMasked();
        if (action == MotionEvent.ACTION_HOVER_ENTER || action == MotionEvent.ACTION_HOVER_MOVE) {
            channel.pointer(ControlChannel.POINTER_MOVE, 0, false, x(event, 0), y(event, 0), 0f, 0f);
        }
        return true;
    }

    @Override
    public boolean onGenericMotionEvent(MotionEvent event) {
        ControlChannel channel = currentChannel();
        if (channel == null) {
            return super.onGenericMotionEvent(event);
        }
        int action = event.getActionMasked();
        if (action == MotionEvent.ACTION_SCROLL) {
            float vertical = event.getAxisValue(MotionEvent.AXIS_VSCROLL);
            float horizontal = event.getAxisValue(MotionEvent.AXIS_HSCROLL);
            if (vertical != 0f || horizontal != 0f) {
                // Positive vertical is "scroll up" (away from the user), as on Android.
                channel.pointer(ControlChannel.POINTER_SCROLL, 0, false,
                        x(event, 0), y(event, 0), horizontal, vertical);
            }
            return true;
        }
        if (action == MotionEvent.ACTION_BUTTON_PRESS || action == MotionEvent.ACTION_BUTTON_RELEASE) {
            if (event.getToolType(0) == MotionEvent.TOOL_TYPE_MOUSE) {
                mouse(channel, event, event.getButtonState());
            }
            return true;
        }
        return super.onGenericMotionEvent(event);
    }

    @Override
    public void onWindowFocusChanged(boolean hasWindowFocus) {
        super.onWindowFocusChanged(hasWindowFocus);
        if (!hasWindowFocus) {
            release();
        }
    }

    /** Lifts every finger and button (input turned off, menu opened, focus lost). */
    void release() {
        ControlChannel channel = source.channel();
        if (channel != null && channel == lastChannel) {
            releaseAll(channel);
        } else {
            resetState();
        }
    }

    private ControlChannel currentChannel() {
        ControlChannel channel = source.channel();
        if (channel != lastChannel) {
            // A new stream starts clean; the host lifted everything when the old one ended.
            if (lastChannel != null && channel == null) {
                releaseAll(lastChannel);
            }
            resetState();
            lastChannel = channel;
        }
        return channel;
    }

    private void fingers(ControlChannel channel, MotionEvent event, int action, int index) {
        switch (action) {
            case MotionEvent.ACTION_DOWN:
            case MotionEvent.ACTION_POINTER_DOWN: {
                int id = event.getPointerId(index);
                int slot = freeSlot();
                if (slot < 0 || id >= slotOfPointer.length) {
                    return; // more than ten fingers: ignore the extra ones
                }
                slotOfPointer[id] = slot;
                slotActive[slot] = true;
                channel.touch(ControlChannel.TOUCH_DOWN, slot, x(event, index), y(event, index));
                return;
            }
            case MotionEvent.ACTION_MOVE:
                for (int i = 0; i < event.getPointerCount(); i++) {
                    int slot = slotOf(event.getPointerId(i));
                    if (slot >= 0) {
                        channel.touch(ControlChannel.TOUCH_MOVE, slot, x(event, i), y(event, i));
                    }
                }
                return;
            case MotionEvent.ACTION_UP:
            case MotionEvent.ACTION_POINTER_UP: {
                int id = event.getPointerId(index);
                int slot = slotOf(id);
                if (slot >= 0) {
                    channel.touch(ControlChannel.TOUCH_MOVE, slot, x(event, index), y(event, index));
                    channel.touch(ControlChannel.TOUCH_UP, slot, 0f, 0f);
                    slotActive[slot] = false;
                    slotOfPointer[id] = -1;
                }
                if (action == MotionEvent.ACTION_UP) {
                    // Last finger: nothing may stay down, whatever got lost on the way.
                    releaseTouches(channel);
                }
                return;
            }
            default:
        }
    }

    private void stylus(ControlChannel channel, MotionEvent event, int action, int index) {
        float x = x(event, index);
        float y = y(event, index);
        switch (action) {
            case MotionEvent.ACTION_DOWN:
            case MotionEvent.ACTION_POINTER_DOWN: {
                int buttons = event.getButtonState();
                boolean barrel = (buttons & (MotionEvent.BUTTON_STYLUS_PRIMARY
                        | MotionEvent.BUTTON_SECONDARY)) != 0;
                stylusButton = barrel ? ControlChannel.BUTTON_RIGHT : ControlChannel.BUTTON_LEFT;
                channel.pointer(ControlChannel.POINTER_BUTTON, stylusButton, true, x, y, 0f, 0f);
                return;
            }
            case MotionEvent.ACTION_MOVE:
                channel.pointer(ControlChannel.POINTER_MOVE, 0, false, x, y, 0f, 0f);
                return;
            case MotionEvent.ACTION_UP:
            case MotionEvent.ACTION_POINTER_UP:
                if (stylusButton != 0) {
                    channel.pointer(ControlChannel.POINTER_BUTTON, stylusButton, false, x, y, 0f, 0f);
                    stylusButton = 0;
                }
                return;
            default:
        }
    }

    /**
     * Button state of a mouse event delivered as a touch. A contact without any button
     * (injected events, some trackpads) counts as the primary button.
     */
    private static int touchButtons(MotionEvent event, int action) {
        int buttons = event.getButtonState();
        if (buttons == 0 && (action == MotionEvent.ACTION_DOWN || action == MotionEvent.ACTION_MOVE)) {
            return MotionEvent.BUTTON_PRIMARY;
        }
        return buttons;
    }

    private void mouse(ControlChannel channel, MotionEvent event, int buttons) {
        float x = x(event, 0);
        float y = y(event, 0);
        int changed = buttons ^ mouseButtons;
        if (changed == 0) {
            channel.pointer(ControlChannel.POINTER_MOVE, 0, false, x, y, 0f, 0f);
            return;
        }
        int[][] map = {
                {MotionEvent.BUTTON_PRIMARY, ControlChannel.BUTTON_LEFT},
                {MotionEvent.BUTTON_SECONDARY, ControlChannel.BUTTON_RIGHT},
                {MotionEvent.BUTTON_TERTIARY, ControlChannel.BUTTON_MIDDLE},
        };
        for (int[] entry : map) {
            if ((changed & entry[0]) != 0) {
                channel.pointer(ControlChannel.POINTER_BUTTON, entry[1], (buttons & entry[0]) != 0,
                        x, y, 0f, 0f);
            }
        }
        mouseButtons = buttons;
    }

    private void releaseAll(ControlChannel channel) {
        releaseTouches(channel);
        if (stylusButton != 0) {
            channel.pointer(ControlChannel.POINTER_BUTTON, stylusButton, false, 0f, 0f, 0f, 0f);
        }
        if ((mouseButtons & MotionEvent.BUTTON_PRIMARY) != 0) {
            channel.pointer(ControlChannel.POINTER_BUTTON, ControlChannel.BUTTON_LEFT, false, 0f, 0f, 0f, 0f);
        }
        if ((mouseButtons & MotionEvent.BUTTON_SECONDARY) != 0) {
            channel.pointer(ControlChannel.POINTER_BUTTON, ControlChannel.BUTTON_RIGHT, false, 0f, 0f, 0f, 0f);
        }
        if ((mouseButtons & MotionEvent.BUTTON_TERTIARY) != 0) {
            channel.pointer(ControlChannel.POINTER_BUTTON, ControlChannel.BUTTON_MIDDLE, false, 0f, 0f, 0f, 0f);
        }
        resetState();
    }

    private void releaseTouches(ControlChannel channel) {
        boolean any = false;
        for (boolean active : slotActive) {
            any |= active;
        }
        if (any) {
            channel.touch(ControlChannel.TOUCH_CANCEL, 0, 0f, 0f);
        }
        java.util.Arrays.fill(slotActive, false);
        java.util.Arrays.fill(slotOfPointer, -1);
    }

    private void resetState() {
        java.util.Arrays.fill(slotOfPointer, -1);
        java.util.Arrays.fill(slotActive, false);
        stylusButton = 0;
        mouseButtons = 0;
    }

    private int freeSlot() {
        for (int slot = 0; slot < MAX_SLOTS; slot++) {
            if (!slotActive[slot]) {
                return slot;
            }
        }
        return -1;
    }

    private int slotOf(int pointerId) {
        return pointerId >= 0 && pointerId < slotOfPointer.length ? slotOfPointer[pointerId] : -1;
    }

    private float x(MotionEvent event, int index) {
        return normalise(event.getX(index), getWidth());
    }

    private float y(MotionEvent event, int index) {
        return normalise(event.getY(index), getHeight());
    }

    static float normalise(float value, int size) {
        if (size <= 0) {
            return 0f;
        }
        float result = value / size;
        return result < 0f ? 0f : (result > 1f ? 1f : result);
    }
}
