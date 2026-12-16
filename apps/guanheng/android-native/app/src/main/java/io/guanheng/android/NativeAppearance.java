package io.guanheng.android;

import android.content.Context;
import android.content.res.ColorStateList;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.view.Gravity;
import android.view.View;
import android.view.accessibility.AccessibilityNodeInfo;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

final class NativeAppearance {
    static final int CANVAS = 0xff101113;
    static final int SURFACE = 0xff1c1e22;
    static final int BORDER = 0xff292c31;
    static final int INK = 0xfff3f4f6;
    static final int MUTED = 0xffa2a7b1;
    static final int ACCENT = 0xffff8126;
    static final int UP = 0xffff596d;
    static final int DOWN = 0xff36c894;

    static int dp(Context context, int value) {
        return Math.round(value * context.getResources().getDisplayMetrics().density);
    }

    static TextView text(Context context, String value, int sp, boolean bold) {
        TextView view = new TextView(context);
        view.setText(value);
        view.setTextSize(sp);
        view.setTextColor(INK);
        if (bold) view.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        return view;
    }

    static LinearLayout column(Context context) {
        LinearLayout column = new LinearLayout(context);
        column.setOrientation(LinearLayout.VERTICAL);
        return column;
    }

    static LinearLayout row(Context context) {
        LinearLayout row = new LinearLayout(context);
        row.setGravity(Gravity.CENTER_VERTICAL);
        return row;
    }

    static void divider(LinearLayout parent) {
        View line = new View(parent.getContext());
        line.setBackgroundColor(BORDER);
        parent.addView(line, -1, 1);
    }

    static void action(View view, String description, View.OnClickListener click) {
        view.setBackground(new RippleDrawable(ColorStateList.valueOf(0x19ffffff), view.getBackground(),
                background(view.getContext(), 0xffffffff, 8)));
        if (description != null) view.setContentDescription(description);
        view.setOnClickListener(click);
        view.setFocusable(true);
        view.setAccessibilityDelegate(new View.AccessibilityDelegate() {
            @Override public void onInitializeAccessibilityNodeInfo(View host, AccessibilityNodeInfo info) {
                super.onInitializeAccessibilityNodeInfo(host, info);
                info.setClassName(Button.class.getName());
            }
        });
    }

    static GradientDrawable background(Context context, int color, int radius) {
        GradientDrawable shape = new GradientDrawable();
        shape.setColor(color);
        shape.setCornerRadius(dp(context, radius));
        return shape;
    }

    static LinearLayout card(Context context) {
        LinearLayout card = column(context);
        card.setBackground(background(context, SURFACE, 14));
        int space = dp(context, 14);
        card.setPadding(space, space, space, space);
        LinearLayout.LayoutParams placement = new LinearLayout.LayoutParams(-1, -2);
        placement.bottomMargin = dp(context, 12);
        card.setLayoutParams(placement);
        return card;
    }

    static Button button(Context context, String value, boolean emphasized, View.OnClickListener action) {
        Button button = new Button(context);
        button.setAllCaps(false);
        button.setGravity(Gravity.CENTER);
        button.setMinWidth(0);
        button.setMinimumWidth(0);
        button.setMinHeight(dp(context, 48));
        button.setMinimumHeight(dp(context, 48));
        button.setTextSize(14);
        button.setTextColor(emphasized ? CANVAS : INK);
        button.setText(value);
        button.setPadding(dp(context, 8), 0, dp(context, 8), 0);
        button.setBackground(new RippleDrawable(ColorStateList.valueOf(0x33ffffff),
                background(context, emphasized ? ACCENT : SURFACE, 10), null));
        button.setOnClickListener(action);
        return button;
    }
}
