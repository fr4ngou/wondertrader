package io.guanheng.android;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.Path;
import android.view.View;

import static io.guanheng.android.NativeAppearance.dp;

final class NativeIcon extends View {
    enum Kind { BRAND, MARKET, LAYERS, HISTORY, WALLET, SETTINGS, SEARCH, REFRESH, BACK, STAR, EYE, EYE_OFF, PULSE, FILE, LOCK }

    private final Kind kind;
    private final int size;
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Path path = new Path();

    NativeIcon(Context context, Kind kind, int color, int size) {
        super(context);
        this.kind = kind;
        this.size = dp(context, size);
        paint.setColor(color);
        paint.setStyle(Paint.Style.STROKE);
        paint.setStrokeWidth(1.6f);
        paint.setStrokeJoin(Paint.Join.ROUND);
        paint.setStrokeCap(Paint.Cap.ROUND);
    }

    @Override protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        canvas.save();
        canvas.translate((getWidth() - size) / 2f, (getHeight() - size) / 2f);
        canvas.scale(size / 24f, size / 24f);
        switch (kind) {
            case BRAND -> {
                paint.setStrokeWidth(3.4f);
                canvas.drawLine(3, 19, 8.5f, 15, paint);
                canvas.drawLine(7.5f, 21, 15.5f, 12.5f, paint);
                canvas.drawLine(12.5f, 21, 21, 8, paint);
            }
            case MARKET -> {
                canvas.drawLine(5, 4, 5, 21, paint);
                canvas.drawLine(12, 2.5f, 12, 18, paint);
                canvas.drawLine(19, 6, 19, 22, paint);
                block(canvas, 5, 9, 16);
                block(canvas, 12, 6, 13);
                block(canvas, 19, 11, 17);
            }
            case LAYERS -> {
                trace(canvas, 2, 8, 12, 2.5f, 22, 8, 12, 13.5f, 2, 8);
                trace(canvas, 2, 12.5f, 12, 18, 22, 12.5f);
                trace(canvas, 2, 17, 12, 22.5f, 22, 17);
            }
            case HISTORY -> {
                canvas.drawArc(3, 3, 21, 21, 211, 328, false, paint);
                trace(canvas, 3, 3.5f, 3, 11, 10, 11);
                trace(canvas, 8, 16, 11, 13, 14, 15, 17, 9);
            }
            case WALLET -> {
                canvas.drawRoundRect(2.5f, 5, 21.5f, 20, 2, 2, paint);
                trace(canvas, 21.5f, 10, 15.5f, 10, 13, 12, 13, 15, 21.5f, 15);
                canvas.drawPoint(16, 12.5f, paint);
            }
            case SETTINGS -> {
                trace(canvas, 9, 2.5f, 15, 2.5f, 15.8f, 5.7f, 18.9f, 5.7f, 22, 10.5f,
                        19.8f, 12.5f, 21.6f, 15, 18.5f, 20, 15.5f, 19.7f, 14.7f, 22,
                        9, 22, 8.2f, 19.4f, 5.1f, 20, 2.1f, 15, 4.2f, 12.5f, 2, 10.5f,
                        5.1f, 5.7f, 8.2f, 5.7f, 9, 2.5f);
                canvas.drawCircle(12, 12.3f, 3.1f, paint);
            }
            case SEARCH -> {
                canvas.drawCircle(10.2f, 10.2f, 6.2f, paint);
                canvas.drawLine(14.6f, 14.6f, 21, 21, paint);
            }
            case REFRESH -> {
                canvas.drawArc(4, 4, 20, 20, 12, 273, false, paint);
                trace(canvas, 20, 3, 20, 10, 13, 10);
            }
            case BACK -> trace(canvas, 15, 4, 7, 12, 15, 20);
            case STAR -> trace(canvas, 12, 2, 15, 8.7f, 22, 9.4f, 16.6f, 14.3f,
                    18.3f, 21.5f, 12, 17.7f, 5.7f, 21.5f, 7.4f, 14.3f, 2, 9.4f, 9, 8.7f, 12, 2);
            case EYE, EYE_OFF -> {
                path.reset();
                path.moveTo(2, 12);
                path.quadTo(12, -1, 22, 12);
                path.quadTo(12, 25, 2, 12);
                canvas.drawPath(path, paint);
                canvas.drawCircle(12, 12, 2.8f, paint);
                if (kind == Kind.EYE_OFF) canvas.drawLine(3, 21, 21, 3, paint);
            }
            case PULSE -> trace(canvas, 2, 13, 7, 13, 10, 5, 13, 19, 16, 10, 18, 13, 22, 13);
            case FILE -> {
                trace(canvas, 5, 2.5f, 14.5f, 2.5f, 19, 7, 19, 21.5f, 5, 21.5f, 5, 2.5f);
                trace(canvas, 14.5f, 2.5f, 14.5f, 7, 19, 7);
                canvas.drawLine(8, 12, 16, 12, paint);
                canvas.drawLine(8, 16, 16, 16, paint);
            }
            case LOCK -> {
                canvas.drawArc(7, 2.5f, 17, 13, 180, 180, false, paint);
                canvas.drawRoundRect(5, 10, 19, 22, 2, 2, paint);
                canvas.drawLine(12, 14, 12, 18, paint);
            }
        }
        canvas.restore();
    }

    private void block(Canvas canvas, int x, int top, int bottom) {
        paint.setStyle(Paint.Style.FILL);
        canvas.drawRoundRect(x - 2, top, x + 2, bottom, 0.7f, 0.7f, paint);
        paint.setStyle(Paint.Style.STROKE);
    }

    private void trace(Canvas canvas, float... points) {
        path.reset();
        path.moveTo(points[0], points[1]);
        for (int i = 2; i < points.length; i += 2) path.lineTo(points[i], points[i + 1]);
        canvas.drawPath(path, paint);
    }
}
