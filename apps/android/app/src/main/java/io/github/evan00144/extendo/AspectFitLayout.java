package io.github.evan00144.extendo;

import android.content.Context;
import android.widget.FrameLayout;

/**
 * Sizes itself to the largest rectangle with the stream's aspect ratio that fits
 * the space offered by its parent, so the video and cursor overlay are letterboxed
 * instead of stretched when the host resolution differs from the panel's shape.
 */
final class AspectFitLayout extends FrameLayout {
    private int aspectWidth;
    private int aspectHeight;

    AspectFitLayout(Context context) {
        super(context);
    }

    void setAspectRatio(int width, int height) {
        if (width <= 0 || height <= 0 || (width == aspectWidth && height == aspectHeight)) {
            return;
        }
        aspectWidth = width;
        aspectHeight = height;
        requestLayout();
    }

    @Override
    protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
        int availableWidth = MeasureSpec.getSize(widthMeasureSpec);
        int availableHeight = MeasureSpec.getSize(heightMeasureSpec);
        if (aspectWidth <= 0 || aspectHeight <= 0 || availableWidth <= 0 || availableHeight <= 0) {
            super.onMeasure(widthMeasureSpec, heightMeasureSpec);
            return;
        }
        int width = availableWidth;
        int height = (int) ((long) availableWidth * aspectHeight / aspectWidth);
        if (height > availableHeight) {
            height = availableHeight;
            width = (int) ((long) availableHeight * aspectWidth / aspectHeight);
        }
        super.onMeasure(
                MeasureSpec.makeMeasureSpec(width, MeasureSpec.EXACTLY),
                MeasureSpec.makeMeasureSpec(height, MeasureSpec.EXACTLY));
    }

    @Override
    public boolean shouldDelayChildPressedState() {
        return false;
    }
}
