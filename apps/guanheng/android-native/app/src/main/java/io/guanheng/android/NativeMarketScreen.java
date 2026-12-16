package io.guanheng.android;

import android.net.Uri;
import android.os.SystemClock;
import android.text.InputType;
import android.text.TextUtils;
import android.view.Gravity;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

import static io.guanheng.android.NativeAppearance.*;
import static io.guanheng.android.NativeMarketData.*;
import static io.guanheng.android.NativeAccountData.field;
import static io.guanheng.android.NativeAccountData.group;
import static io.guanheng.android.NativeAccountData.symbol;
import static io.guanheng.android.NativePanels.rows;

final class NativeMarketScreen {
    private enum Section {
        FAVORITES("自选"), OBSERVATION("市场观察"), HOLDINGS("持仓"), INDICES("指数");
        final String title;
        Section(String title) { this.title = title; }
    }

    private final NativeActivity app;
    private final Map<String, Summary> summaries = new HashMap<>();
    private Section section = Section.FAVORITES;
    private Security selected;
    private boolean searching;
    private boolean fromSearch;
    private String queryText = "";
    private String period = "1d";
    private String observationId;
    private int visibleFavorites = 8;
    private int searchRequest;
    private int homePosition;
    private ScrollView scroller;
    private JSONObject watchlist;
    private Quote activeQuote;

    NativeMarketScreen(NativeActivity app) { this.app = app; }

    boolean back() {
        if (selected != null) {
            selected = null;
            activeQuote = null;
            searching = fromSearch;
            if (app.returnToAccount()) return true;
        } else if (searching) {
            searching = false;
        } else if (observationId != null) {
            observationId = null;
        } else return false;
        app.open(NativeActivity.Tab.MARKET);
        return true;
    }

    void header(LinearLayout root) {
        LinearLayout toolbar = row(app);
        toolbar.setPadding(dp(app, selected == null && !searching ? 14 : 2), 0, dp(app, 6), 0);
        boolean home = selected == null && !searching;
        if (home) {
            toolbar.addView(new NativeIcon(app, NativeIcon.Kind.BRAND, ACCENT, 25), dp(app, 29), dp(app, 45));
        } else {
            toolbar.addView(icon(NativeIcon.Kind.BACK, "返回", INK, view -> back()), dp(app, 48), dp(app, 52));
        }
        LinearLayout title = column(app);
        title.setPadding(dp(app, home ? 7 : 1), 0, 0, 0);
        title.addView(text(app, selected != null ? selected.label() : searching ? "搜索证券" : "观衡", home ? 25 : 20, true));
        if (selected != null) title.addView(secondary(selected.code(), 11));
        toolbar.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
        if (!searching) toolbar.addView(icon(NativeIcon.Kind.SEARCH, "搜索", INK, view -> {
            if (selected == null) rememberScroll();
            selected = null;
            activeQuote = null;
            searching = true;
            queryText = "";
            app.touchSession();
            app.open(NativeActivity.Tab.MARKET);
        }), dp(app, 48), dp(app, 52));
        if (!searching) toolbar.addView(icon(NativeIcon.Kind.REFRESH, "刷新行情", INK, view -> {
            rememberScroll();
            summaries.clear();
            activeQuote = null;
            app.touchSession();
            app.open(NativeActivity.Tab.MARKET);
        }), dp(app, 48), dp(app, 52));
        if (selected != null) renderStar(toolbar, selected.code());
        root.addView(toolbar, -1, dp(app, 57));
        if (home) {
            LinearLayout tabs = row(app);
            tabs.setPadding(dp(app, 11), 0, dp(app, 11), 0);
            for (Section item : Section.values()) {
                addTab(tabs, item.title, section == item, () -> {
                    if (item == section) return;
                    section = item;
                    homePosition = 0;
                    observationId = null;
                    app.touchSession();
                    app.open(NativeActivity.Tab.MARKET);
                });
            }
            root.addView(tabs);
        }
        divider(root);
    }

    void render(LinearLayout body, ScrollView scroll) {
        scroller = scroll;
        if (selected != null) renderDetail(body);
        else if (searching) renderSearch(body);
        else switch (section) {
            case FAVORITES -> renderFavorites(body);
            case OBSERVATION -> renderObservation(body);
            case HOLDINGS -> renderHoldings(body);
            case INDICES -> {
                body.setPadding(dp(app, 14), dp(app, 9), dp(app, 14), 0);
                tableHeader(body);
                for (Security index : INDICES) summaryRow(body, index);
            }
        }
    }

    private void renderFavorites(LinearLayout body) {
        LinearLayout indices = row(app);
        indices.setPadding(dp(app, 12), dp(app, 13), dp(app, 12), dp(app, 14));
        for (Security index : INDICES) indexTile(indices, index);
        body.addView(indices);
        divider(body);
        LinearLayout list = column(app);
        list.setPadding(dp(app, 14), dp(app, 5), dp(app, 14), dp(app, 8));
        body.addView(list);
        tableHeader(list);
        LinearLayout rows = column(app);
        list.addView(rows);
        rows.addView(app.hint("正在读取自选…"));
        if (watchlist != null) fillFavorites(rows, watchlist);
        app.request(api -> api.get(LIST), data -> {
            if (watchlist == null || watchlist.optLong("version", -1) != data.optLong("version", -1)
                    || !watchlist.optString("watchlist_id").equals(data.optString("watchlist_id"))) fillFavorites(rows, data);
            watchlist = data;
        }, failure -> {
            watchlist = null;
            rows.removeAllViews();
            rows.addView(app.hint(NativeActivity.error(failure)));
        });
        TextView add = caption("＋ 添加自选", 14, ACCENT, true);
        add.setGravity(Gravity.CENTER);
        action(add, null, view -> {
            rememberScroll();
            searching = true;
            queryText = "";
            app.open(NativeActivity.Tab.MARKET);
        });
        list.addView(add, -1, dp(app, 52));
    }

    private void fillFavorites(LinearLayout rows, JSONObject data) {
        rows.removeAllViews();
        JSONArray codes = data.optJSONArray("symbols");
        if (codes == null || codes.length() == 0) rows.addView(app.hint("自选为空。搜索证券后可加入自选。"));
        else {
            for (int i = 0; i < Math.min(codes.length(), visibleFavorites); i++) {
                String code = codes.optString(i);
                if (code.matches(SYMBOL)) summaryRow(rows, new Security(code, ""));
            }
            if (codes.length() > visibleFavorites) {
                TextView more = caption("查看更多自选", 14, ACCENT, false);
                more.setGravity(Gravity.CENTER);
                action(more, null, view -> {
                    rememberScroll();
                    visibleFavorites += 8;
                    fillFavorites(rows, data);
                });
                rows.addView(more, -1, dp(app, 48));
            }
        }
        ScrollView current = scroller;
        int position = homePosition;
        if (position > 0) current.post(() -> current.scrollTo(0, position));
    }

    private void indexTile(LinearLayout group, Security index) {
        LinearLayout tile = column(app);
        tile.setBackground(background(app, SURFACE, 9));
        tile.setPadding(dp(app, 9), dp(app, 9), dp(app, 9), dp(app, 6));
        LinearLayout.LayoutParams place = new LinearLayout.LayoutParams(0, -2, 1);
        place.setMargins(dp(app, 3), 0, dp(app, 3), 0);
        group.addView(tile, place);
        action(tile, index.label(), view -> select(index));
        tile.addView(caption(index.label(), 12, MUTED, false));
        TextView value = caption("—", 16, INK, true);
        TextView ratio = caption("—", 11, MUTED, true);
        TextView source = caption("", 9, MUTED, false);
        tile.addView(value);
        tile.addView(ratio);
        tile.addView(source);
        FrameLayout trend = new FrameLayout(app);
        tile.addView(trend, -1, dp(app, 25));
        loadSummary(index, loaded -> {
            Quote quote = loaded.quote();
            if (quote == null) return;
            quoteLabel(source, quote, () -> {
                int tint = quote.expired() ? MUTED : changeColor(quote.change());
                value.setText(number(quote.last(), 2));
                value.setTextColor(tint);
                ratio.setText(percent(quote.change()));
                ratio.setTextColor(tint);
                spark(trend, loaded.trace(), tint, true);
            });
        });
    }

    private void tableHeader(LinearLayout parent) {
        LinearLayout row = row(app);
        addCell(row, secondary("名称", 11), 1.24f, Gravity.START);
        addCell(row, secondary("分时", 11), 0.77f, Gravity.CENTER);
        addCell(row, secondary("最新价", 11), 0.88f, Gravity.END);
        addCell(row, secondary("涨跌幅", 11), 0.9f, Gravity.END);
        parent.addView(row, -1, dp(app, 31));
        divider(parent);
    }

    private void summaryRow(LinearLayout parent, Security item) {
        LinearLayout line = row(app);
        String name = item.label().isEmpty() ? item.code() : item.label();
        LinearLayout identity = column(app);
        TextView label = caption(name, 15, INK, true);
        identity.addView(label);
        identity.addView(secondary(item.code(), 10));
        line.addView(identity, new LinearLayout.LayoutParams(0, -2, 1.24f));
        FrameLayout trend = new FrameLayout(app);
        trend.setPadding(dp(app, 3), 0, dp(app, 3), 0);
        line.addView(trend, new LinearLayout.LayoutParams(0, dp(app, 31), .77f));
        TextView last = caption("—", 15, MUTED, true);
        last.setGravity(Gravity.END);
        TextView source = secondary("", 9);
        source.setGravity(Gravity.END);
        LinearLayout price = column(app);
        price.addView(last, -1, -2);
        price.addView(source, -1, -2);
        line.addView(price, new LinearLayout.LayoutParams(0, -2, .88f));
        FrameLayout right = new FrameLayout(app);
        right.setPadding(dp(app, 8), 0, 0, 0);
        TextView badge = caption("—", 12, MUTED, true);
        badge.setGravity(Gravity.CENTER);
        right.addView(badge, new FrameLayout.LayoutParams(-1, dp(app, 27), Gravity.CENTER_VERTICAL));
        line.addView(right, new LinearLayout.LayoutParams(0, dp(app, 53), .9f));
        parent.addView(line, -1, dp(app, 56));
        divider(parent);
        action(line, name + " " + item.code(), view -> select(item));
        loadSummary(item, loaded -> {
            Security resolved = loaded.security();
            label.setText(resolved.label());
            line.setContentDescription(resolved.label() + " " + resolved.code());
            line.setOnClickListener(view -> select(resolved));
            Quote quote = loaded.quote();
            if (quote == null) return;
            quoteLabel(source, quote, () -> {
                int color = quote.expired() ? MUTED : changeColor(quote.change());
                last.setText(number(quote.last(), digits(resolved)));
                last.setTextColor(color);
                badge.setText(percent(quote.change()));
                badge.setTextColor(quote.expired() ? MUTED : INK);
                badge.setBackground(background(app, quote.expired() ? BORDER : quote.change() > 0 ? 0xffbd354d
                        : quote.change() < 0 ? 0xff167957 : BORDER, 4));
                spark(trend, loaded.trace(), color, false);
            });
        });
    }

    private void loadSummary(Security security, java.util.function.Consumer<Summary> done) {
        Summary cached = summaries.get(security.code());
        if (cached != null) {
            done.accept(cached);
            if (!cached.needsRefresh()) return;
        }
        app.request(api -> {
            Security resolved = security.label().isEmpty() ? identify(api, security.code()) : security;
            Quote latest = quote(api, security.code());
            List<Double> trace;
            try {
                trace = intraday(series(api, security.code(), "1m", 240));
            } catch (NativeApi.ResponseError failure) {
                if (failure.status == 401) throw failure;
                trace = List.of();
            }
            return new Summary(resolved, latest, trace, SystemClock.elapsedRealtime());
        }, result -> {
            summaries.put(security.code(), result);
            done.accept(result);
        }, failure -> { });
    }

    private void renderSearch(LinearLayout body) {
        body.setPadding(dp(app, 15), dp(app, 9), dp(app, 15), dp(app, 10));
        LinearLayout form = row(app);
        EditText query = new EditText(app);
        query.setContentDescription("证券代码、简称或拼音");
        query.setSingleLine();
        query.setInputType(InputType.TYPE_CLASS_TEXT);
        query.setImeOptions(EditorInfo.IME_ACTION_SEARCH);
        query.setTextSize(15);
        query.setHint("代码、简称或拼音");
        query.setText(queryText);
        form.addView(query, new LinearLayout.LayoutParams(0, dp(app, 48), 1));
        body.addView(form);
        LinearLayout results = column(app);
        body.addView(results);
        Runnable submit = () -> {
            String term = query.getText().toString().strip();
            if (term.isEmpty() || term.length() > 42) {
                query.setError("请输入有效的证券代码、简称或拼音");
                return;
            }
            queryText = term;
            app.hideKeyboard();
            app.touchSession();
            results.removeAllViews();
            results.addView(app.hint("正在搜索…"));
            int issued = ++searchRequest;
            app.request(api -> search(api, term), matches -> {
                if (issued != searchRequest) return;
                results.removeAllViews();
                if (matches.isEmpty()) results.addView(app.hint("没有匹配的证券"));
                for (Security match : matches) securityLink(results, match, match.code());
            }, failure -> {
                if (issued != searchRequest) return;
                results.removeAllViews();
                results.addView(app.hint(NativeActivity.error(failure)));
                String code = term.toUpperCase(Locale.ROOT);
                if (code.matches(SYMBOL)) securityLink(results, new Security(code, code), "按代码查看");
            });
        };
        form.addView(icon(NativeIcon.Kind.SEARCH, "执行搜索", ACCENT, view -> submit.run()), dp(app, 48), dp(app, 48));
        query.setOnEditorActionListener((view, action, event) -> {
            if (action != EditorInfo.IME_ACTION_SEARCH) return false;
            submit.run();
            return true;
        });
        if (!queryText.isEmpty()) submit.run();
    }

    void select(Security security) {
        if (!searching) rememberScroll();
        fromSearch = searching;
        searching = false;
        selected = security;
        Summary cached = summaries.get(security.code());
        activeQuote = cached == null ? null : cached.quote();
        period = "1d";
        app.touchSession();
        app.open(NativeActivity.Tab.MARKET);
    }

    private void renderDetail(LinearLayout body) {
        Security security = selected;
        LinearLayout heading = column(app);
        heading.setPadding(dp(app, 16), dp(app, 14), dp(app, 16), 0);
        body.addView(heading);
        showQuote(heading, security, activeQuote);
        if (activeQuote == null || activeQuote.expired()) app.request(api -> quote(api, security.code()), data -> {
            if (data != null) activeQuote = data;
            showQuote(heading, security, activeQuote);
        }, failure -> showQuote(heading, security, activeQuote));
        LinearLayout periods = row(app);
        periods.setPadding(dp(app, 9), 0, dp(app, 9), 0);
        for (String[] item : new String[][]{{"trace", "分时"}, {"1m", "1分"}, {"5m", "5分"}, {"1d", "日K"}, {"1w", "周K"}}) {
            addTab(periods, item[1], period.equals(item[0]), () -> {
                if (period.equals(item[0])) return;
                period = item[0];
                app.touchSession();
                app.open(NativeActivity.Tab.MARKET);
            });
        }
        body.addView(periods);
        divider(body);
        LinearLayout plot = column(app);
        plot.setPadding(dp(app, 13), dp(app, 8), dp(app, 13), dp(app, 5));
        body.addView(plot);
        plot.addView(app.hint("正在读取图表…"));
        String chosen = period;
        app.request(api -> series(api, security.code(), chosen.equals("trace") ? "1m" : chosen, chosen.equals("trace") ? 240 : 120), data -> {
            plot.removeAllViews();
            if (data.bars().isEmpty()) {
                plot.addView(app.hint(data.reason()));
                return;
            }
            if (chosen.equals("trace")) {
                NativeMarketChart.Trace trace = new NativeMarketChart.Trace(app, intraday(data), ACCENT, true);
                trace.setContentDescription("分时走势图");
                plot.addView(trace, -1, dp(app, 220));
            } else {
                NativeMarketChart chart = new NativeMarketChart(app, data.bars(), digits(security));
                plot.addView(chart, -1, dp(app, 312));
            }
            Bar last = data.bars().get(data.bars().size() - 1);
            plot.addView(app.hint((data.kind().equals("qmt_proxy") ? "QMT" : "WonderTrader") + " · "
                    + last.when().replace('T', ' ')));
        }, failure -> {
            plot.removeAllViews();
            plot.addView(app.hint(NativeActivity.error(failure)));
        });
        divider(body);
        renderPositionDetail(body, security.code());
    }

    private void showQuote(LinearLayout container, Security security, Quote quote) {
        container.removeAllViews();
        double change = quote == null ? Double.NaN : quote.change();
        int color = changeColor(change);
        LinearLayout price = row(app);
        TextView value = caption(quote == null ? "—" : number(quote.last(), digits(security)), 35, color, true);
        price.addView(value);
        TextView diff = caption(Double.isFinite(change) ? signed(quote.last() - quote.previous(), digits(security))
                + "   " + percent(change) : "—", 15, color, true);
        diff.setPadding(dp(app, 12), 0, 0, 0);
        price.addView(diff);
        container.addView(price);
        TextView source = secondary("报价暂不可用", 11);
        container.addView(source);
        if (quote == null) return;
        quoteLabel(source, quote, () -> {
            String time = quote.when().replace('T', ' ');
            source.setText(quote.source() + " · " + (quote.snapshot() ? time : date(time)));
            int tint = quote.expired() ? MUTED : changeColor(change);
            value.setTextColor(tint);
            diff.setTextColor(tint);
        });
        LinearLayout stats = row(app);
        stats.setPadding(0, dp(app, 13), 0, dp(app, 6));
        info(stats, "开盘", quote.open(), digits(security));
        info(stats, "最高", quote.high(), digits(security));
        info(stats, "最低", quote.low(), digits(security));
        info(stats, "昨收", quote.previous(), digits(security));
        container.addView(stats);
    }

    private void quoteLabel(TextView label, Quote quote, Runnable apply) {
        label.setTag(quote);
        Runnable update = () -> {
            if (label.getTag() != quote) return;
            label.setText(quote.source());
            apply.run();
        };
        update.run();
        if (quote.snapshot()) {
            long remaining = quote.expiresAt() - SystemClock.elapsedRealtime();
            if (remaining > 0) label.postDelayed(update, remaining);
            else update.run();
        }
    }

    private void renderStar(LinearLayout toolbar, String code) {
        FrameLayout slot = new FrameLayout(app);
        toolbar.addView(slot, dp(app, 48), dp(app, 52));
        app.request(api -> api.get(LIST), data -> {
            watchlist = data;
            JSONArray symbols = data.optJSONArray("symbols");
            if (symbols == null || !data.optBoolean("editable")) return;
            List<String> replacement = new ArrayList<>();
            boolean found = false;
            for (int i = 0; i < symbols.length(); i++) {
                String symbol = symbols.optString(i);
                if (code.equals(symbol)) found = true;
                else replacement.add(symbol);
            }
            if (!found) replacement.add(code);
            slot.addView(icon(NativeIcon.Kind.STAR, found ? "移出自选" : "加入自选", found ? ACCENT : MUTED, view -> {
                view.setEnabled(false);
                app.touchSession();
                app.request(api -> api.write("PUT", LIST, NativeApi.object("schema_version", data.getString("schema_version"),
                        "watchlist_id", data.getString("watchlist_id"), "expected_version", data.getLong("version"),
                        "symbols", new JSONArray(replacement))), result -> {
                    watchlist = null;
                    app.open(NativeActivity.Tab.MARKET);
                }, failure -> {
                    watchlist = null;
                    android.widget.Toast.makeText(app, "未确认保存，请返回自选核对", android.widget.Toast.LENGTH_LONG).show();
                });
            }), -1, -1);
        }, failure -> { });
    }

    private void renderHoldings(LinearLayout body) {
        LinearLayout panel = inset(body);
        panel.addView(caption("持仓", 17, INK, true));
        TextView status = app.hint("正在读取持仓…");
        panel.addView(status);
        app.request(api -> api.get(ACCOUNT), report -> {
            JSONObject positions = group(report, "position");
            if (!completePositions(report, positions, status)) return;
            List<JSONObject> items = rows(positions, "rows");
            if (items.isEmpty()) status.setText("当前账户无持仓");
            else status.setText(positionState(positions));
            for (JSONObject item : items) {
                String symbol = symbol(item);
                String stats = "数量 " + number(field(item, "quantity"), 0) + "   浮动盈亏 " + signed(field(item, "float_profit"), 2);
                if (symbol.matches(SYMBOL)) securityLink(panel, new Security(symbol, symbol), stats);
                else panel.addView(app.hint(symbol + " · " + stats));
            }
        }, failure -> status.setText(NativeActivity.error(failure)));
    }

    private void renderPositionDetail(LinearLayout body, String security) {
        LinearLayout panel = inset(body);
        panel.addView(caption("持仓概览", 16, INK, true));
        TextView status = app.hint("正在读取持仓…");
        panel.addView(status);
        app.request(api -> api.get(ACCOUNT), report -> {
            JSONObject positions = group(report, "position");
            if (!completePositions(report, positions, status)) return;
            List<JSONObject> owned = rows(positions, "rows");
            owned.removeIf(item -> !security.equals(symbol(item)));
            if (owned.isEmpty()) {
                String state = positionState(positions);
                status.setText(state.isEmpty() ? "当前账户没有该证券的持仓" : state);
                return;
            }
            status.setText(positionState(positions));
            if (status.length() == 0) status.setVisibility(View.GONE);
            for (JSONObject item : owned) {
                if (owned.size() > 1) panel.addView(app.hint(NativeAccountData.fieldText(item, "direction")));
                LinearLayout stats = row(app);
                info(stats, "数量", field(item, "quantity"), 0);
                info(stats, "成本", field(item, "average_price"), 3);
                info(stats, "浮动盈亏", field(item, "float_profit"), 2);
                panel.addView(stats);
            }
        }, failure -> status.setText(NativeActivity.error(failure)));
    }

    private boolean completePositions(JSONObject report, JSONObject positions, TextView status) {
        if ("complete".equals(positions.optString("status"))) return true;
        status.setText(message(positions, "reason", message(report, "reason", "当前账户持仓暂不可用")));
        return false;
    }

    private String positionState(JSONObject positions) {
        if ("stale".equals(positions.optString("freshness"))) return "上次持仓 · 未更新";
        return message(positions, "reason", "");
    }

    private void renderObservation(LinearLayout body) {
        LinearLayout panel = inset(body);
        panel.addView(caption("观察指标", 18, INK, true));
        TextView status = app.hint("正在读取观察指标…");
        panel.addView(status);
        String current = observationId;
        if (current == null) {
            app.request(api -> api.get(OBSERVATION + "catalog"), data -> {
                status.setText("更新于 " + date(data.optString("published_at")));
                JSONArray rows = data.optJSONArray("datasets");
                if (rows == null || rows.length() == 0) status.setText("暂无观察指标");
                else for (int i = 0; i < rows.length(); i++) {
                    JSONObject metric = rows.optJSONObject(i);
                    if (metric == null || !metric.optString("id").matches("[a-zA-Z0-9_.-]+")) continue;
                    TextView link = caption(metric.optString("label") + "   ›", 15, INK, true);
                    action(link, null, view -> {
                        observationId = metric.optString("id");
                        app.open(NativeActivity.Tab.MARKET);
                    });
                    link.setGravity(Gravity.CENTER_VERTICAL);
                    panel.addView(link, -1, dp(app, 50));
                    divider(panel);
                }
            }, failure -> status.setText(NativeActivity.error(failure)));
        } else {
            TextView back = caption("‹  全部指标", 13, ACCENT, true);
            action(back, null, view -> back());
            back.setGravity(Gravity.CENTER_VERTICAL);
            panel.addView(back, 0, new LinearLayout.LayoutParams(-1, dp(app, 48)));
            app.request(api -> api.get(OBSERVATION + "history/" + Uri.encode(current)), data -> {
                JSONArray rows = data.optJSONArray("points");
                List<Double> points = new ArrayList<>();
                if (rows != null) for (int i = 0; i < rows.length(); i++) {
                    JSONObject point = rows.optJSONObject(i);
                    if (point != null && Double.isFinite(point.optDouble("value"))) points.add(point.optDouble("value"));
                }
                status.setText(points.isEmpty() ? "此指标暂无数据" : "最近有效值  " + number(points.get(points.size() - 1), 2));
                if (!points.isEmpty()) panel.addView(new NativeMarketChart.Trace(app, points, ACCENT, true), -1, dp(app, 185));
            }, failure -> status.setText(NativeActivity.error(failure)));
        }
    }

    private void securityLink(LinearLayout parent, Security match, String detail) {
        LinearLayout link = row(app);
        LinearLayout labels = column(app);
        labels.addView(caption(match.label(), 16, INK, true));
        labels.addView(secondary(detail, 12));
        link.addView(labels, new LinearLayout.LayoutParams(0, -2, 1));
        link.addView(secondary("›", 22));
        parent.addView(link, -1, dp(app, 57));
        divider(parent);
        action(link, match.label() + " " + match.code(), view -> select(match));
    }

    private LinearLayout inset(LinearLayout parent) {
        LinearLayout panel = column(app);
        panel.setPadding(dp(app, 16), dp(app, 13), dp(app, 16), dp(app, 10));
        parent.addView(panel, -1, -2);
        return panel;
    }

    private void info(LinearLayout group, String name, double value, int decimals) {
        LinearLayout item = column(app);
        item.addView(secondary(name, 11));
        item.addView(caption(number(value, decimals), 14, INK, true));
        group.addView(item, new LinearLayout.LayoutParams(0, -2, 1));
    }

    private NativeIcon icon(NativeIcon.Kind kind, String label, int color, View.OnClickListener click) {
        NativeIcon icon = new NativeIcon(app, kind, color, 21);
        action(icon, label, click);
        return icon;
    }

    private void addTab(LinearLayout group, String title, boolean selected, Runnable click) {
        LinearLayout item = column(app);
        TextView label = caption(title, 14, selected ? INK : MUTED, selected);
        label.setGravity(Gravity.CENTER);
        item.addView(label, new LinearLayout.LayoutParams(-1, 0, 1));
        View bar = new View(app);
        if (selected) bar.setBackgroundColor(ACCENT);
        LinearLayout.LayoutParams underline = new LinearLayout.LayoutParams(dp(app, 23), dp(app, 2));
        underline.gravity = Gravity.CENTER_HORIZONTAL;
        item.addView(bar, underline);
        group.addView(item, new LinearLayout.LayoutParams(0, dp(app, 48), 1));
        item.setSelected(selected);
        action(item, title, view -> click.run());
    }

    private void addCell(LinearLayout row, TextView view, float width, int gravity) {
        view.setGravity(gravity | Gravity.CENTER_VERTICAL);
        row.addView(view, new LinearLayout.LayoutParams(0, -2, width));
    }

    private void spark(FrameLayout box, List<Double> points, int tint, boolean shaded) {
        box.removeAllViews();
        if (points.size() >= 2) box.addView(new NativeMarketChart.Trace(app, points, tint, shaded), -1, -1);
    }

    void rememberScroll() {
        if (scroller != null && selected == null && !searching) homePosition = scroller.getScrollY();
    }

    private TextView secondary(String value, int size) { return caption(value, size, MUTED, false); }

    private TextView caption(String value, int size, int color, boolean bold) {
        TextView label = text(app, value, size, bold);
        label.setSingleLine();
        label.setEllipsize(TextUtils.TruncateAt.END);
        label.setTextColor(color);
        return label;
    }

    private static int changeColor(double value) { return value > 0 ? UP : value < 0 ? DOWN : MUTED; }
    private static int digits(Security security) {
        return security.code().startsWith("5") || security.code().startsWith("15") ? 3 : 2;
    }
}
