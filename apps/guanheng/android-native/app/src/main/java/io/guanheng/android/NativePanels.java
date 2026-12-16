package io.guanheng.android;

import android.app.AlertDialog;
import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.text.TextUtils;
import android.view.Gravity;
import android.view.View;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.function.IntConsumer;

import static io.guanheng.android.NativeAppearance.*;

final class NativePanels {
    static final int BLUE = 0xff75a9ff;

    static TextView label(Context context, String value, int size, int color, boolean bold) {
        TextView label = text(context, value, size, bold);
        label.setTextColor(color);
        return label;
    }

    static TextView caption(Context context, String value) { return label(context, value, 12, MUTED, false); }

    static void section(LinearLayout parent, String title) {
        Context context = parent.getContext();
        TextView text = label(context, title, 15, INK, true);
        text.setPadding(0, dp(context, 13), 0, dp(context, 7));
        parent.addView(text);
    }

    static LinearLayout panel(LinearLayout parent) {
        Context context = parent.getContext();
        LinearLayout panel = column(context);
        panel.setBackground(background(context, SURFACE, 9));
        panel.setPadding(dp(context, 12), dp(context, 9), dp(context, 12), dp(context, 9));
        LinearLayout.LayoutParams margin = new LinearLayout.LayoutParams(-1, -2);
        margin.bottomMargin = dp(context, 8);
        parent.addView(panel, margin);
        return panel;
    }

    static void tabs(LinearLayout parent, String[] titles, int selected, IntConsumer click) {
        Context context = parent.getContext();
        LinearLayout row = row(context);
        for (int i = 0; i < titles.length; i++) {
            int index = i;
            LinearLayout cell = column(context);
            boolean active = i == selected;
            TextView text = label(context, titles[i], 14, active ? INK : MUTED, active);
            text.setGravity(Gravity.CENTER);
            cell.addView(text, new LinearLayout.LayoutParams(-1, 0, 1));
            View line = new View(context);
            if (active) line.setBackgroundColor(ACCENT);
            LinearLayout.LayoutParams underline = new LinearLayout.LayoutParams(dp(context, 24), dp(context, 2));
            underline.gravity = Gravity.CENTER_HORIZONTAL;
            cell.addView(line, underline);
            action(cell, titles[i], view -> click.accept(index));
            cell.setSelected(active);
            row.addView(cell, new LinearLayout.LayoutParams(0, dp(context, 48), 1));
        }
        parent.addView(row);
        divider(parent);
    }

    static LinearLayout toolbar(LinearLayout root, String title, Runnable back) {
        Context context = root.getContext();
        LinearLayout bar = row(context);
        bar.setPadding(dp(context, back == null ? 16 : 2), 0, dp(context, 8), 0);
        if (back != null) icon(bar, NativeIcon.Kind.BACK, "返回", INK, back);
        TextView heading = label(context, title, 23, INK, true);
        bar.addView(heading, new LinearLayout.LayoutParams(0, -2, 1));
        root.addView(bar, -1, dp(context, 55));
        return bar;
    }

    static void icon(LinearLayout parent, NativeIcon.Kind kind, String title, int color, Runnable callback) {
        Context context = parent.getContext();
        NativeIcon icon = new NativeIcon(context, kind, color, 20);
        action(icon, title, view -> callback.run());
        parent.addView(icon, dp(context, 48), dp(context, 48));
    }

    static void topAction(LinearLayout parent, String title, Runnable callback) {
        Context context = parent.getContext();
        TextView label = label(context, title, 14, ACCENT, true);
        label.setGravity(Gravity.CENTER);
        label.setPadding(dp(context, 10), 0, dp(context, 10), 0);
        action(label, title, view -> callback.run());
        parent.addView(label, -2, dp(context, 48));
    }

    static LinearLayout entry(LinearLayout parent, String name, String value, Runnable callback) {
        Context context = parent.getContext();
        LinearLayout row = row(context);
        row.setMinimumHeight(dp(context, 49));
        TextView title = label(context, name, 15, INK, false);
        title.setPadding(dp(context, 2), dp(context, 6), dp(context, 8), dp(context, 6));
        row.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
        TextView detail = caption(context, value);
        detail.setGravity(Gravity.END);
        detail.setMaxLines(2);
        detail.setEllipsize(TextUtils.TruncateAt.END);
        detail.setMaxWidth(dp(context, 158));
        row.addView(detail);
        if (callback != null) {
            TextView chevron = caption(context, "  ›");
            chevron.setTextSize(20);
            row.addView(chevron);
            action(row, value.isEmpty() ? name : name + " " + value, view -> callback.run());
        }
        parent.addView(row, -1, -2);
        divider(parent);
        return row;
    }

    static void metric(LinearLayout row, String name, String value, int color, int size) {
        Context context = row.getContext();
        LinearLayout cell = column(context);
        cell.addView(caption(context, name));
        cell.addView(label(context, value, size, color, true));
        row.addView(cell, new LinearLayout.LayoutParams(0, -2, 1));
    }

    static String money(double value) { return Double.isFinite(value) ? String.format(Locale.ROOT, "%,.2f", value) : "—"; }
    static String signedMoney(double value) { return Double.isFinite(value) ? (value > 0 ? "+" : "") + money(value) : "—"; }
    static int movement(double value) { return value > 0 ? UP : value < 0 ? DOWN : INK; }
    static JSONObject at(JSONObject object, String key) {
        JSONObject child = object == null ? null : object.optJSONObject(key);
        return child == null ? new JSONObject() : child;
    }
    static List<String> keys(JSONObject object) {
        List<String> keys = new ArrayList<>();
        object.keys().forEachRemaining(keys::add);
        return keys;
    }
    static List<JSONObject> rows(JSONObject object, String key) {
        JSONArray array = object.optJSONArray(key);
        List<JSONObject> rows = new ArrayList<>();
        if (array != null) for (int i = 0; i < array.length(); i++) {
            JSONObject row = array.optJSONObject(i);
            if (row != null) rows.add(row);
        }
        return rows;
    }
    static void show(Context context, String title, String message) {
        new AlertDialog.Builder(context).setTitle(title).setMessage(message).setPositiveButton("关闭", null).show();
    }

    static void trend(LinearLayout parent, String description, List<Double> values, String first, String last, int color, int height) {
        Context context = parent.getContext();
        if (values.size() < 2) return;
        FrameLayout plot = new FrameLayout(context);
        plot.setContentDescription(description);
        plot.addView(new View(context) {
            final Paint grid = new Paint();
            @Override protected void onDraw(Canvas canvas) {
                grid.setColor(BORDER);
                for (int i = 0; i < 4; i++) {
                    float y = (getHeight() - 1f) * i / 3;
                    canvas.drawLine(0, y, getWidth(), y, grid);
                }
            }
        }, -1, -1);
        plot.addView(new NativeMarketChart.Trace(context, values, color, true), -1, -1);
        LinearLayout.LayoutParams placement = new LinearLayout.LayoutParams(-1, dp(context, height));
        placement.topMargin = dp(context, 8);
        parent.addView(plot, placement);
        if (!first.isEmpty() && !last.isEmpty()) {
            LinearLayout dates = row(context);
            dates.addView(caption(context, first), new LinearLayout.LayoutParams(0, -2, 1));
            dates.addView(caption(context, last));
            parent.addView(dates);
        }
    }
}
