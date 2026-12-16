package io.guanheng.android;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.Shader;
import android.os.Bundle;
import android.view.GestureDetector;
import android.view.MotionEvent;
import android.view.ScaleGestureDetector;
import android.view.View;
import android.view.accessibility.AccessibilityNodeInfo;

import java.util.List;

import static io.guanheng.android.NativeAppearance.*;
import static io.guanheng.android.NativeMarketData.*;

final class NativeMarketChart extends View {
    private static final int[] WINDOWS = {5, 10, 20};
    private static final int[] MA_COLORS = {0xffff9c56, 0xffb994ff, 0xff6da8fa};
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final List<Bar> bars;
    private final int digits;
    private final double[][] averages;
    private final ScaleGestureDetector scale;
    private final GestureDetector gestures;
    private int start;
    private int visible;
    private int cursor = -1;
    private float dragRemainder;
    private float scaleFactor = 1;

    NativeMarketChart(Context context, List<Bar> bars, int digits) {
        super(context);
        this.bars = bars;
        this.digits = digits;
        visible = Math.min(bars.size(), 48);
        start = bars.size() - visible;
        averages = makeAverages();
        describe();
        scale = new ScaleGestureDetector(context, new ScaleGestureDetector.SimpleOnScaleGestureListener() {
            @Override public boolean onScaleBegin(ScaleGestureDetector detector) {
                scaleFactor = visible;
                getParent().requestDisallowInterceptTouchEvent(true);
                return true;
            }
            @Override public boolean onScale(ScaleGestureDetector detector) {
                scaleFactor = Math.max(Math.min(bars.size(), 8), Math.min(bars.size(), scaleFactor / detector.getScaleFactor()));
                zoom(Math.round(scaleFactor), detector.getFocusX());
                return true;
            }
        });
        scale.setQuickScaleEnabled(false);
        gestures = new GestureDetector(context, new GestureDetector.SimpleOnGestureListener() {
            @Override public boolean onDown(MotionEvent event) { return true; }
            @Override public boolean onScroll(MotionEvent initial, MotionEvent current, float dx, float dy) {
                if (scale.isInProgress() || initial == null) return true;
                if (cursor >= 0) {
                    mark(current.getX());
                    return true;
                }
                if (Math.abs(current.getX() - initial.getX()) <= Math.abs(current.getY() - initial.getY())) return false;
                getParent().requestDisallowInterceptTouchEvent(true);
                dragRemainder += dx * visible / plotWidth();
                int moved = (int) dragRemainder;
                dragRemainder -= moved;
                start = Math.max(0, Math.min(bars.size() - visible, start + moved));
                invalidate();
                return true;
            }
            @Override public boolean onDoubleTap(MotionEvent event) {
                return performClick();
            }
            @Override public void onLongPress(MotionEvent event) {
                getParent().requestDisallowInterceptTouchEvent(true);
                mark(event.getX());
            }
        });
    }

    @Override public boolean onTouchEvent(MotionEvent event) {
        if (event.getActionMasked() == MotionEvent.ACTION_POINTER_DOWN) {
            getParent().requestDisallowInterceptTouchEvent(true);
        }
        scale.onTouchEvent(event);
        if (event.getPointerCount() < 2 && !scale.isInProgress()) gestures.onTouchEvent(event);
        if (event.getActionMasked() == MotionEvent.ACTION_CANCEL || event.getActionMasked() == MotionEvent.ACTION_UP) {
            getParent().requestDisallowInterceptTouchEvent(false);
            cursor = -1;
            dragRemainder = 0;
            invalidate();
        }
        return true;
    }

    @Override public boolean performClick() {
        super.performClick();
        int count = visible <= Math.min(bars.size(), 12) ? Math.min(bars.size(), 48)
                : Math.max(Math.min(bars.size(), 8), visible / 2);
        zoom(count, plotWidth() / 2);
        return true;
    }

    @Override public void onInitializeAccessibilityNodeInfo(AccessibilityNodeInfo info) {
        super.onInitializeAccessibilityNodeInfo(info);
        info.addAction(new AccessibilityNodeInfo.AccessibilityAction(AccessibilityNodeInfo.ACTION_CLICK, "缩放 K 线"));
    }

    @Override public boolean performAccessibilityAction(int action, Bundle arguments) {
        return action == AccessibilityNodeInfo.ACTION_CLICK ? performClick() : super.performAccessibilityAction(action, arguments);
    }

    private void zoom(int count, float focus) {
        float position = Math.max(0f, Math.min(1f, focus / plotWidth()));
        start = Math.max(0, Math.min(bars.size() - count, start + Math.round((visible - count) * position)));
        visible = count;
        cursor = -1;
        describe();
        invalidate();
    }

    private void mark(float x) {
        cursor = start + Math.max(0, Math.min(visible - 1, (int) (x / plotWidth() * visible)));
        invalidate();
    }

    private void describe() { setContentDescription("K 线图，显示 " + visible + " 根。双指或双击缩放，长按查看价位。"); }
    private float plotWidth() { return Math.max(1, getWidth() - dp(getContext(), 45)); }

    private double[][] makeAverages() {
        double[][] values = new double[WINDOWS.length][bars.size()];
        for (int j = 0; j < WINDOWS.length; j++) {
            double sum = 0;
            int period = WINDOWS[j];
            for (int i = 0; i < bars.size(); i++) {
                sum += bars.get(i).close();
                if (i >= period) sum -= bars.get(i - period).close();
                values[j][i] = i + 1 >= period ? sum / period : Double.NaN;
            }
        }
        return values;
    }

    @Override protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        int end = start + visible;
        double min = Double.POSITIVE_INFINITY;
        double max = Double.NEGATIVE_INFINITY;
        double largestVolume = 0;
        for (int i = start; i < end; i++) {
            Bar bar = bars.get(i);
            min = Math.min(min, bar.low());
            max = Math.max(max, bar.high());
            if (Double.isFinite(bar.volume())) largestVolume = Math.max(largestVolume, bar.volume());
            for (double[] line : averages) if (Double.isFinite(line[i])) {
                min = Math.min(min, line[i]);
                max = Math.max(max, line[i]);
            }
        }
        double padded = Math.max((max - min) * .07, max * .001);
        min -= padded;
        max += padded;
        float right = plotWidth();
        float top = dp(getContext(), 26);
        float bottom = getHeight() - dp(getContext(), 76);
        if (bottom <= top) return;
        float step = right / visible;
        float volumeBottom = getHeight() - dp(getContext(), 18);
        float bodyHalf = Math.max(1, step * .31f);
        paint.setStrokeWidth(dp(getContext(), 1));
        paint.setTextSize(dp(getContext(), 10));
        for (int i = 0; i <= 5; i++) {
            float y = top + (bottom - top) * i / 5;
            paint.setColor(BORDER);
            canvas.drawLine(0, y, right, y, paint);
            paint.setColor(MUTED);
            canvas.drawText(number(max - (max - min) * i / 5, digits), right + dp(getContext(), 4), y + dp(getContext(), 3), paint);
        }
        paint.setColor(MUTED);
        canvas.drawText("成交量", 0, bottom + dp(getContext(), 13), paint);
        for (int i = start; i < end; i++) {
            Bar bar = bars.get(i);
            float x = (i - start + .5f) * step;
            paint.setColor(bar.close() >= bar.open() ? UP : DOWN);
            float yOpen = y(bar.open(), min, max, top, bottom);
            float yClose = y(bar.close(), min, max, top, bottom);
            canvas.drawLine(x, y(bar.high(), min, max, top, bottom), x, y(bar.low(), min, max, top, bottom), paint);
            canvas.drawRect(x - bodyHalf, Math.min(yOpen, yClose), x + bodyHalf, Math.max(Math.min(yOpen, yClose) + 1, Math.max(yOpen, yClose)), paint);
            if (largestVolume > 0 && bar.volume() > 0) {
                paint.setAlpha(156);
                canvas.drawRect(x - bodyHalf, volumeBottom - (float) (bar.volume() / largestVolume) * dp(getContext(), 34),
                        x + bodyHalf, volumeBottom, paint);
                paint.setAlpha(255);
            }
        }
        for (int j = 0; j < WINDOWS.length; j++) {
            paint.setColor(MA_COLORS[j]);
            canvas.drawText("MA" + WINDOWS[j] + " " + number(averages[j][cursor >= 0 ? cursor : end - 1], digits),
                    right * j / WINDOWS.length, dp(getContext(), 12), paint);
            for (int i = start + 1; i < end; i++) {
                if (Double.isFinite(averages[j][i - 1])) canvas.drawLine((i - start - .5f) * step,
                        y(averages[j][i - 1], min, max, top, bottom), (i - start + .5f) * step,
                        y(averages[j][i], min, max, top, bottom), paint);
            }
        }
        paint.setColor(MUTED);
        canvas.drawText(axisLabel(bars.get(start).when()), 0, getHeight() - dp(getContext(), 3), paint);
        String endLabel = axisLabel(bars.get(end - 1).when());
        canvas.drawText(endLabel, right - paint.measureText(endLabel), getHeight() - dp(getContext(), 3), paint);
        if (cursor >= 0) {
            float x = (cursor - start + .5f) * step;
            Bar target = bars.get(cursor);
            float y = y(target.close(), min, max, top, bottom);
            paint.setColor(MUTED);
            canvas.drawLine(x, top, x, volumeBottom, paint);
            canvas.drawLine(0, y, right, y, paint);
            paint.setColor(INK);
            canvas.drawText(axisLabel(target.when()) + "  收 " + number(target.close(), digits),
                    dp(getContext(), 6), bottom + dp(getContext(), 13), paint);
        }
    }

    private static float y(double value, double min, double max, float top, float bottom) {
        return top + (float) ((max - value) / (max - min)) * (bottom - top);
    }

    private static String axisLabel(String timestamp) {
        return timestamp.length() >= 16 && !timestamp.substring(11, 16).equals("00:00")
                ? timestamp.substring(5, 16).replace('T', ' ') : date(timestamp);
    }

    static final class Trace extends View {
        private final List<Double> points;
        private final int tint;
        private final boolean shaded;
        private final Path path = new Path();
        private final Path fill = new Path();
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private Shader shading;

        Trace(Context context, List<Double> points, int tint, boolean shaded) {
            super(context);
            this.points = points;
            this.tint = tint;
            this.shaded = shaded;
        }

        @Override protected void onSizeChanged(int width, int height, int previousWidth, int previousHeight) {
            if (shaded && height > 0) shading = new LinearGradient(0, 0, 0, height,
                    (tint & 0xffffff) | 0x36000000, tint & 0xffffff, Shader.TileMode.CLAMP);
        }

        @Override protected void onDraw(Canvas canvas) {
            super.onDraw(canvas);
            if (points.size() < 2) return;
            double min = Double.POSITIVE_INFINITY, max = Double.NEGATIVE_INFINITY;
            for (double p : points) {
                min = Math.min(min, p);
                max = Math.max(max, p);
            }
            float top = dp(getContext(), 4);
            float bottom = getHeight() - top;
            float right = getWidth() - 1;
            float step = right / (points.size() - 1);
            path.reset();
            for (int i = 0; i < points.size(); i++) {
                float y = max == min ? (top + bottom) / 2 : y(points.get(i), min, max, top, bottom);
                if (i == 0) path.moveTo(0, y);
                else path.lineTo(i * step, y);
            }
            if (shading != null) {
                fill.set(path);
                fill.lineTo(right, getHeight());
                fill.lineTo(0, getHeight());
                fill.close();
                paint.setStyle(Paint.Style.FILL);
                paint.setShader(shading);
                canvas.drawPath(fill, paint);
                paint.setShader(null);
            }
            paint.setColor(tint);
            paint.setStyle(Paint.Style.STROKE);
            paint.setStrokeWidth(Math.max(1f, getResources().getDisplayMetrics().density * .85f));
            canvas.drawPath(path, paint);
        }
    }
}
