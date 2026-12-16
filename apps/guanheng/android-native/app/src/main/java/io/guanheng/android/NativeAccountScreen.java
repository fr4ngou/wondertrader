package io.guanheng.android;

import android.app.AlertDialog;
import android.app.Dialog;
import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.drawable.ColorDrawable;
import android.view.Gravity;
import android.view.Window;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONObject;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;

import static io.guanheng.android.NativeAppearance.*;
import static io.guanheng.android.NativeAccountData.*;
import static io.guanheng.android.NativeMarketData.*;
import static io.guanheng.android.NativePanels.*;

final class NativeAccountScreen {
    private final NativeActivity app;
    private int tab;
    private int sort;
    private boolean masked;
    private boolean monthly = true;
    private String environment = "";
    private TextView environmentBadge;

    NativeAccountScreen(NativeActivity app) { this.app = app; }

    void header(LinearLayout root) {
        LinearLayout bar = toolbar(root, "账户", null);
        environmentBadge = label(app, environment, 12, MUTED, true);
        environmentBadge.setPadding(dp(app, 7), dp(app, 3), dp(app, 7), dp(app, 3));
        environmentBadge.setBackground(background(app, SURFACE, 5));
        environmentBadge.setVisibility(environment.isEmpty() ? android.view.View.GONE : android.view.View.VISIBLE);
        bar.addView(environmentBadge);
        icon(bar, masked ? NativeIcon.Kind.EYE_OFF : NativeIcon.Kind.EYE, masked ? "显示账户金额" : "隐藏账户金额", INK, () -> {
            masked = !masked;
            app.open(NativeActivity.Tab.ACCOUNT);
        });
        icon(bar, NativeIcon.Kind.REFRESH, "刷新账户", INK, () -> app.open(NativeActivity.Tab.ACCOUNT));
    }

    void render(LinearLayout body) {
        tabs(body, new String[]{"总览", "持仓", "委托", "成交"}, tab, index -> {
            tab = index;
            app.touchSession();
            app.open(NativeActivity.Tab.ACCOUNT);
        });
        LinearLayout content = column(app);
        body.addView(content);
        TextView status = app.hint("正在读取账户…");
        content.addView(status);
        String path = tab == 0 && !masked ? ACCOUNT + "?equity_days=" + (monthly ? 30 : 7) : ACCOUNT;
        app.request(api -> api.get(path), data -> {
            content.removeAllViews();
            JSONObject groups = at(data, "groups");
            JSONObject group = at(groups, switch (tab) {
                case 1 -> "position"; case 2 -> "order"; case 3 -> "deal"; default -> "account";
            });
            JSONObject source = at(group, "source");
            environment = switch (source.optString("environment")) {
                case "simulation" -> "仿真"; case "live" -> "实盘"; default -> "";
            };
            environmentBadge.setText(environment);
            environmentBadge.setVisibility(environment.isEmpty() ? android.view.View.GONE : android.view.View.VISIBLE);
            if (!group.optString("status").equals("complete")) {
                content.addView(app.hint(message(group, "reason", message(data, "reason", "当前账户数据暂不可用"))));
            } else if ("stale".equals(group.optString("freshness"))) {
                content.addView(app.hint("上次账户快照 · " + group.optString("observed_at") + " · 未更新"));
            }
            List<JSONObject> values = rows(group, "rows");
            switch (tab) {
                case 0 -> overview(content, group, values, at(groups, "position"), at(data, "equity_history"));
                case 1 -> holdings(content, values);
                case 2, 3 -> records(content, values, tab == 3);
                default -> { }
            }
        }, failure -> status.setText(NativeActivity.error(failure)));
    }

    private void overview(LinearLayout body, JSONObject account, List<JSONObject> values, JSONObject positions, JSONObject history) {
        JSONObject current = values.size() == 1 ? values.get(0) : new JSONObject();
        LinearLayout balance = panel(body);
        balance.addView(caption(app, "总资产（元）"));
        balance.addView(label(app, amount(field(current, "total_asset")), 34, INK, true));
        LinearLayout figures = row(app);
        double pnl = field(current, "float_profit");
        metric(figures, "可用资金", amount(field(current, "available")), INK, 17);
        metric(figures, "浮动盈亏", signedAmount(pnl), masked ? INK : movement(pnl), 17);
        balance.addView(figures);
        LinearLayout trend = panel(body);
        LinearLayout heading = row(app);
        heading.addView(label(app, "资产走势", 16, INK, true), new LinearLayout.LayoutParams(0, -2, 1));
        topAction(heading, monthly ? "近一月" : "近一周", () -> {
            monthly = !monthly;
            app.open(NativeActivity.Tab.ACCOUNT);
        });
        trend.addView(heading);
        if (!masked) renderTrend(trend, history);
        else trend.addView(app.hint("资产走势已隐藏"));
        section(body, "资产分布");
        double market = field(current, "market_value");
        double cash = field(current, "available");
        String scope = account.optString("scope_id", "");
        String day = account.optString("trading_day", "");
        boolean comparable = !scope.isBlank() && scope.equals(positions.optString("scope_id", ""))
                && !day.isBlank() && day.equals(positions.optString("trading_day", ""))
                && "fresh".equals(account.optString("freshness")) && "fresh".equals(positions.optString("freshness"));
        LinearLayout assets = panel(body);
        if (!Double.isFinite(market) && comparable) market = aggregate(rows(positions, "rows"), "market_value");
        if (!masked && market >= 0 && cash >= 0 && market + cash > 0) {
            LinearLayout layout = row(app);
            Ring ring = new Ring(app, (float) (market / (market + cash)));
            layout.addView(ring, dp(app, 100), dp(app, 100));
            LinearLayout key = column(app);
            key.setPadding(dp(app, 16), 0, 0, 0);
            key.addView(label(app, "●  持仓市值  " + amount(market), 13, ACCENT, true));
            key.addView(label(app, "●  可用资金  " + amount(cash), 13, BLUE, true));
            layout.addView(key, new LinearLayout.LayoutParams(0, -2, 1));
            assets.addView(layout);
        } else assets.addView(app.hint(masked ? "资产分布已隐藏" : "暂无同一账户批次的可用资金与持仓市值"));
        entry(body, "交易记录", "", () -> { tab = 3; app.open(NativeActivity.Tab.ACCOUNT); });
    }

    private void renderTrend(LinearLayout panel, JSONObject history) {
        List<Double> values = new ArrayList<>();
        List<String> dates = new ArrayList<>();
        for (JSONObject point : rows(history, "points")) {
            double value = point.optDouble("total_equity");
            if (!Double.isFinite(value)) continue;
            values.add(value);
            dates.add(date(point.optString("occurred_at")));
        }
        if (values.size() < 2) panel.addView(app.hint(message(history, "reason", "当前服务器未发布账户估值历史")));
        else trend(panel, "账户资产走势", values, dates.get(0), dates.get(dates.size() - 1), UP, 121);
    }

    private void holdings(LinearLayout body, List<JSONObject> values) {
        LinearLayout strip = panel(body);
        LinearLayout metrics = row(app);
        double profit = aggregate(values, "float_profit");
        metric(metrics, "持仓市值", amount(aggregate(values, "market_value")), INK, 19);
        metric(metrics, "浮动盈亏", signedAmount(profit), masked ? INK : movement(profit), 19);
        strip.addView(metrics);
        String[] sorts = {"来源顺序", "市值降序", "浮动盈亏降序"};
        entry(body, "全部持仓（" + values.size() + "）", sorts[sort], () -> new AlertDialog.Builder(app)
                .setTitle("持仓排序").setSingleChoiceItems(sorts, sort, (dialog, index) -> {
                    sort = index;
                    dialog.dismiss();
                    app.open(NativeActivity.Tab.ACCOUNT);
                }).setNegativeButton("取消", null).show());
        if (values.isEmpty()) body.addView(app.hint("没有可显示的持仓"));
        if (sort != 0) values.sort(Comparator.comparingDouble(item -> {
            double value = field(item, sort == 1 ? "market_value" : "float_profit");
            return Double.isFinite(value) ? -value : Double.POSITIVE_INFINITY;
        }));
        for (JSONObject item : values) {
            String symbol = symbol(item);
            LinearLayout summary = column(app);
            double pnl = field(item, "float_profit");
            LinearLayout first = row(app);
            TextView identity = label(app, symbol, 16, INK, true);
            first.addView(identity, new LinearLayout.LayoutParams(0, -2, 1));
            first.addView(label(app, signedAmount(pnl), 17, masked ? INK : movement(pnl), true));
            summary.addView(first);
            LinearLayout facts = row(app);
            metric(facts, "持仓", masked ? "••••" : number(field(item, "quantity"), 0), INK, 14);
            metric(facts, "成本", masked ? "••••" : number(field(item, "average_price"), 3), INK, 14);
            metric(facts, "市值", amount(field(item, "market_value")), INK, 14);
            summary.addView(facts);
            summary.setPadding(dp(app, 2), dp(app, 13), dp(app, 3), dp(app, 13));
            body.addView(summary);
            divider(body);
            if (symbol.matches(SYMBOL)) {
                action(summary, "查看 " + symbol + " 持仓", view -> showPosition(item, identity.getText().toString(), symbol));
                app.request(api -> identify(api, symbol), security -> identity.setText(security.label() + "  " + symbol), ignored -> { });
            }
        }
    }

    private void showPosition(JSONObject item, String name, String code) {
        Dialog sheet = new Dialog(app);
        sheet.requestWindowFeature(Window.FEATURE_NO_TITLE);
        LinearLayout content = column(app);
        content.setPadding(dp(app, 20), dp(app, 14), dp(app, 20), dp(app, 24));
        content.setBackground(background(app, SURFACE, 15));
        LinearLayout heading = row(app);
        heading.addView(label(app, name, 20, INK, true), new LinearLayout.LayoutParams(0, -2, 1));
        topAction(heading, "关闭", sheet::dismiss);
        content.addView(heading);
        LinearLayout amounts = row(app);
        metric(amounts, "持仓数量", masked ? "••••" : number(field(item, "quantity"), 0), INK, 18);
        metric(amounts, "可卖数量", masked ? "••••" : number(field(item, "sellable"), 0), INK, 18);
        content.addView(amounts);
        LinearLayout valuation = row(app);
        valuation.setPadding(0, dp(app, 13), 0, dp(app, 13));
        double pnl = field(item, "float_profit");
        metric(valuation, "持仓市值", amount(field(item, "market_value")), INK, 18);
        metric(valuation, "浮动盈亏", signedAmount(pnl), masked ? INK : movement(pnl), 18);
        content.addView(valuation);
        content.addView(button(app, "查看行情", true, view -> {
            sheet.dismiss();
            app.openMarket(new Security(code, name));
        }));
        sheet.setContentView(content);
        Window window = sheet.getWindow();
        if (window != null) {
            window.setBackgroundDrawable(new ColorDrawable(0x00000000));
            window.setGravity(Gravity.BOTTOM);
        }
        sheet.show();
        if (window != null) window.setLayout(-1, -2);
    }

    private void records(LinearLayout body, List<JSONObject> values, boolean deals) {
        section(body, deals ? "成交记录" : "委托记录");
        if (values.isEmpty()) body.addView(app.hint("没有可显示的记录"));
        for (JSONObject item : values) {
            String symbol = symbol(item);
            String time = fieldText(item, "time");
            String state = deals ? "成交" : fieldText(item, "state");
            entry(body, symbol, state + "  ·  " + time, () -> show(app, deals ? "成交详情" : "委托详情",
                    symbol + "\n时间  " + time + "\n状态  " + state
                            + "\n数量  " + (masked ? "••••" : number(field(item, "quantity"), 0))
                            + "\n价格  " + amount(field(item, "price"))));
        }
    }

    private String amount(double value) { return masked ? "••••" : money(value); }
    private String signedAmount(double value) { return masked ? "••••" : signedMoney(value); }

    private static double aggregate(List<JSONObject> values, String name) {
        if (values.isEmpty()) return Double.NaN;
        double result = 0;
        for (JSONObject row : values) {
            double number = field(row, name);
            if (!Double.isFinite(number)) return Double.NaN;
            result += number;
        }
        return result;
    }

    private static final class Ring extends android.view.View {
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final float fraction;
        Ring(Context context, float fraction) { super(context); this.fraction = fraction; }
        @Override protected void onDraw(Canvas output) {
            float edge = dp(getContext(), 10);
            paint.setStyle(Paint.Style.STROKE);
            paint.setStrokeWidth(dp(getContext(), 9));
            paint.setColor(BLUE);
            output.drawArc(edge, edge, getWidth() - edge, getHeight() - edge, -90, 360, false, paint);
            paint.setColor(ACCENT);
            output.drawArc(edge, edge, getWidth() - edge, getHeight() - edge, -90, 360 * fraction, false, paint);
            paint.setStyle(Paint.Style.FILL);
            paint.setTextAlign(Paint.Align.CENTER);
            paint.setTextSize(dp(getContext(), 15));
            paint.setColor(INK);
            output.drawText(Math.round(100 * fraction) + "%", getWidth() / 2f, getHeight() / 2f, paint);
            paint.setTextSize(dp(getContext(), 9));
            paint.setColor(MUTED);
            output.drawText("持仓占比", getWidth() / 2f, getHeight() / 2f + dp(getContext(), 14), paint);
        }
    }
}
