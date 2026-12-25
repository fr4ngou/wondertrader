package io.guanheng.android;

import android.app.AlertDialog;
import android.app.DatePickerDialog;
import android.text.InputType;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONObject;

import java.time.LocalDate;
import java.time.ZoneId;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

import static io.guanheng.android.NativeAppearance.*;
import static io.guanheng.android.NativeMarketData.*;
import static io.guanheng.android.NativePanels.*;

/** Market data collection configuration, daily receipts, manual day retry & range backfill. */
final class NativeCollectionView {
    private final NativeActivity app;
    private final NativeSettingsScreen settings;
    private LocalDate rangeStart;
    private LocalDate rangeEnd;
    private boolean latestManifest;
    private boolean overwrite;
    private boolean periodM1 = true;
    private boolean periodM5 = true;
    private boolean periodD1 = true;
    private String rangeSymbols = "";
    private long rangePollSeq;

    NativeCollectionView(NativeActivity app, NativeSettingsScreen settings) {
        this.app = app;
        this.settings = settings;
        LocalDate today = LocalDate.now(ZoneId.of("Asia/Shanghai"));
        this.rangeEnd = today;
        this.rangeStart = today.minusDays(7);
    }

    void render(LinearLayout body) {
        renderConfigCard(body);
        renderArchiveStatusAndReceipts(body);
        renderRangeBackfill(body);
    }

    private void renderConfigCard(LinearLayout body) {
        section(body, "行情采集配置");
        LinearLayout card = panel(body);
        TextView note = app.hint("正在读取采集配置…");
        card.addView(note);
        app.request(api -> api.get("/admin/api/config"), current -> {
            note.setVisibility(android.view.View.GONE);
            long version = current.optLong("version");
            JSONObject cfg = at(current, "config");
            JSONObject col = at(cfg, "collection");
            card.addView(caption(app, "配置版本：" + version
                    + (current.optBoolean("web_restart_required") ? " · 需重启 Web" : "")));
            settings.quickServiceButtons(card, "collection", "采集服务");
            CheckBox enabledBox = new CheckBox(app);
            enabledBox.setText("启用采集服务");
            enabledBox.setChecked(cfg.optBoolean("collection_enabled"));
            card.addView(enabledBox);
            EditText storageRoot = app.field(card, "行情存储根目录（绝对路径）", InputType.TYPE_CLASS_TEXT);
            storageRoot.setText(cfg.optString("storage_root", ""));
            EditText archiveTime = app.field(card, "正式归档时间（HH:MM，15:30–23:59）", InputType.TYPE_CLASS_TEXT);
            archiveTime.setText(col.optString("archive_time", "22:00"));
            EditText contracts = app.field(card, "自选采集清单路径（可选，绝对路径）", InputType.TYPE_CLASS_TEXT);
            contracts.setText(col.optString("contracts", ""));
            buttonRow(card, button(app, "保存采集配置", true, v -> {
                String t = archiveTime.getText().toString().strip();
                String tErr = ParityLogic.validateArchiveTime(t);
                if (tErr != null) { archiveTime.setError(tErr); return; }
                try {
                    JSONObject nextCol = NativeApi.object(
                            "archive_time", t,
                            "archive_tick", false,
                            "contracts", contracts.getText().toString().strip());
                    JSONObject patch = NativeApi.object(
                            "collection_enabled", enabledBox.isChecked(),
                            "storage_root", storageRoot.getText().toString().strip(),
                            "collection", nextCol);
                    settings.saveConfigPatch(version, patch, v);
                } catch (Exception err) {
                    show(app, "参数无效", NativeActivity.error(err));
                }
            }));
        }, err -> note.setText(NativeActivity.error(err)));
    }

    private void renderArchiveStatusAndReceipts(LinearLayout body) {
        section(body, "归档进度与回执");
        LinearLayout card = panel(body);
        TextView progressText = app.hint("正在读取归档进度…");
        card.addView(progressText);
        app.request(api -> api.get("/v1/ui/archive/status"), status -> {
            JSONObject prog = at(status, "progress");
            if (prog.length() > 0) {
                String line = "交易日 " + message(prog, "trading_day", "—")
                        + " · 已完成 " + prog.optInt("completed_count") + "/" + prog.optInt("total_count")
                        + " · 待处理 " + prog.optInt("pending_count")
                        + " · 停牌 " + prog.optInt("suspended_count")
                        + (prog.optBoolean("in_progress") ? " · 进行中" : "")
                        + (prog.optBoolean("interrupted") ? " · 已中断" : "");
                progressText.setText(line);
            } else {
                progressText.setText("归档状态：" + status.optString("status", "unknown")
                        + (status.optBoolean("unverified") ? "（待核实）" : ""));
            }
        }, err -> progressText.setText("进度暂不可用：" + NativeActivity.error(err)));

        EditText retryDay = app.field(card, "单日补数重试（YYYYMMDD）", InputType.TYPE_CLASS_NUMBER);
        buttonRow(card, button(app, "提交当日补跑", false, v -> {
            String raw = retryDay.getText().toString().strip();
            try {
                int day = Integer.parseInt(raw);
                if (day < 19900101 || day > 29991231) throw new NumberFormatException();
                v.setEnabled(false);
                app.request(api -> api.postAdmin("/admin/api/collection/retry", NativeApi.object("day", day)),
                        res -> { Toast.makeText(app, "已登记 " + day + " 补跑", Toast.LENGTH_SHORT).show(); settings.reopenCurrent(); },
                        err -> { v.setEnabled(true); show(app, "补跑失败", NativeActivity.error(err)); });
            } catch (Exception err) {
                retryDay.setError("请输入 YYYYMMDD 有效日期");
            }
        }));

        TextView rNote = app.hint("正在读取归档回执…");
        card.addView(rNote);
        app.request(api -> api.get("/admin/api/collection/receipts"), result -> {
            List<JSONObject> receipts = rows(result, "receipts");
            rNote.setText(receipts.isEmpty() ? "暂无归档回执" : "最近回执 " + receipts.size() + " 天");
            int limit = Math.min(receipts.size(), 20);
            for (int i = 0; i < limit; i++) {
                JSONObject item = receipts.get(i);
                String dayRaw = item.optString("day", "");
                String labelDay = NativeBacktestReport.day(dayRaw);
                String state = item.optString("state", "unknown")
                        + (item.optBoolean("retry") ? "·补跑" : "")
                        + (item.optBoolean("interrupted") ? "·中断" : "");
                entry(card, labelDay, state + " " + item.optInt("completed_count") + "/" + item.optInt("total_count"),
                        () -> showReceiptDetail(item, dayRaw, labelDay));
            }
        }, err -> rNote.setText(NativeActivity.error(err)));
    }

    private void showReceiptDetail(JSONObject item, String dayRaw, String labelDay) {
        StringBuilder sb = new StringBuilder();
        sb.append("日期：").append(labelDay).append('\n');
        sb.append("状态：").append(item.optString("state", "—")).append('\n');
        sb.append("完成/总数：").append(item.optInt("completed_count")).append(" / ").append(item.optInt("total_count")).append('\n');
        sb.append("停牌/无数据：").append(item.optInt("suspended_count")).append(" / ").append(item.optInt("no_data_count")).append('\n');
        if (!item.isNull("auto_retry_count")) {
            sb.append("自动重试：").append(item.optInt("auto_retry_count")).append(" / ").append(item.optInt("auto_retry_limit")).append('\n');
        }
        JSONObject failures = at(item, "failures");
        if (failures.length() > 0) {
            sb.append("\n失败项（").append(failures.length()).append("）：\n");
            int count = 0;
            for (String k : keys(failures)) {
                sb.append("• ").append(k).append("：").append(failures.optString(k)).append('\n');
                if (++count >= 12) { sb.append("…\n"); break; }
            }
        }
        JSONArray retained = item.optJSONArray("retained_on_empty");
        if (retained != null && retained.length() > 0) {
            sb.append("\n空数据保留：").append(item.optInt("retained_on_empty_count", retained.length())).append(" 项\n");
        }
        app.showDialog(new AlertDialog.Builder(app).setTitle("归档回执 " + labelDay).setMessage(sb.toString().trim())
                .setNegativeButton("关闭", null)
                .setPositiveButton("补跑此日", (d, w) -> {
                    try {
                        int dayInt = Integer.parseInt(dayRaw.replace("-", ""));
                        app.request(api -> api.postAdmin("/admin/api/collection/retry", NativeApi.object("day", dayInt)),
                                res -> { Toast.makeText(app, "已登记补跑 " + labelDay, Toast.LENGTH_SHORT).show(); settings.reopenCurrent(); },
                                err -> show(app, "补跑失败", NativeActivity.error(err)));
                    } catch (Exception err) {
                        show(app, "日期无效", NativeActivity.error(err));
                    }
                }));
    }

    private void renderRangeBackfill(LinearLayout body) {
        section(body, "区间补数任务");
        LinearLayout statusCard = panel(body);
        refreshRangeStatus(statusCard);

        section(body, "发起区间补数");
        LinearLayout form = panel(body);
        CheckBox latestBox = new CheckBox(app);
        latestBox.setText("使用最近采集清单全部证券");
        latestBox.setChecked(latestManifest);
        EditText symbolsEdit = new EditText(app);
        symbolsEdit.setContentDescription("证券代码（逗号分隔，如 510300.SH, 000001.SZ）");
        symbolsEdit.setInputType(InputType.TYPE_CLASS_TEXT);
        symbolsEdit.setSingleLine();
        symbolsEdit.setTextColor(INK);
        symbolsEdit.setMinHeight(dp(app, 48));
        symbolsEdit.setText(rangeSymbols);
        symbolsEdit.setEnabled(!latestManifest);
        CheckBox cbM1 = new CheckBox(app); cbM1.setText("m1"); cbM1.setChecked(periodM1);
        CheckBox cbM5 = new CheckBox(app); cbM5.setText("m5"); cbM5.setChecked(periodM5);
        CheckBox cbD1 = new CheckBox(app); cbD1.setText("d1"); cbD1.setChecked(periodD1);
        CheckBox overwriteBox = new CheckBox(app);
        overwriteBox.setText("覆盖已有记录（仅替换来源完整的当日记录）");
        overwriteBox.setChecked(overwrite);
        Runnable snapshotForm = () -> {
            latestManifest = latestBox.isChecked();
            rangeSymbols = symbolsEdit.getText().toString();
            periodM1 = cbM1.isChecked();
            periodM5 = cbM5.isChecked();
            periodD1 = cbD1.isChecked();
            overwrite = overwriteBox.isChecked();
        };

        entry(form, "开始日期", rangeStart.toString(), () -> { snapshotForm.run(); pickDate(true); });
        entry(form, "结束日期", rangeEnd.toString(), () -> { snapshotForm.run(); pickDate(false); });
        form.addView(latestBox);
        form.addView(app.hint("证券代码（逗号分隔，如 510300.SH, 000001.SZ）"));
        form.addView(symbolsEdit, -1, -2);
        latestBox.setOnCheckedChangeListener((btn, checked) -> {
            latestManifest = checked;
            symbolsEdit.setEnabled(!checked);
            if (checked) {
                rangeSymbols = "";
                symbolsEdit.setText("");
            }
        });
        LinearLayout periodsRow = row(app);
        periodsRow.addView(cbM1, new LinearLayout.LayoutParams(0, -2, 1));
        periodsRow.addView(cbM5, new LinearLayout.LayoutParams(0, -2, 1));
        periodsRow.addView(cbD1, new LinearLayout.LayoutParams(0, -2, 1));
        form.addView(periodsRow);
        form.addView(overwriteBox);

        buttonRow(form, button(app, "开始补数", true, v -> {
            periodM1 = cbM1.isChecked();
            periodM5 = cbM5.isChecked();
            periodD1 = cbD1.isChecked();
            overwrite = overwriteBox.isChecked();
            rangeSymbols = symbolsEdit.getText().toString().strip();
            int startInt = toYmd(rangeStart);
            int endInt = toYmd(rangeEnd);
            List<String> periods = new ArrayList<>();
            if (periodM1) periods.add("m1");
            if (periodM5) periods.add("m5");
            if (periodD1) periods.add("d1");
            List<String> symbols = new ArrayList<>();
            if (!latestManifest && !rangeSymbols.isBlank()) {
                for (String s : rangeSymbols.split("[,，\\s]+")) {
                    if (!s.isBlank()) symbols.add(s.strip().toUpperCase(Locale.ROOT));
                }
            }
            String err = ParityLogic.validateRangeRequest(startInt, endInt, symbols, periods, latestManifest);
            if (err != null) { show(app, "参数无效", err); return; }
            Runnable send = () -> {
                try {
                    JSONObject payload = NativeApi.object(
                            "start", startInt,
                            "end", endInt,
                            "symbols", new JSONArray(symbols),
                            "periods", new JSONArray(periods),
                            "overwrite", overwrite,
                            "latest_manifest", latestManifest);
                    v.setEnabled(false);
                    app.request(api -> api.postAdmin("/admin/api/collection/range", payload),
                            res -> {
                                show(app, "已创建补数任务", "任务 ID：" + res.optString("id") + "\n可在 Web 端核对同一任务 ID 进度。");
                                settings.reopenCurrent();
                            },
                            failure -> { v.setEnabled(true); show(app, "发起补数失败", NativeActivity.error(failure)); });
                } catch (Exception ex) {
                    show(app, "参数无效", NativeActivity.error(ex));
                }
            };
            if (overwrite || latestManifest) {
                String scopeDesc = latestManifest ? "最近采集清单全部证券" : String.join("、", symbols);
                String modeDesc = overwrite ? "将替换所选周期中来源完整的当日记录。" : "仅补缺失记录。";
                app.showDialog(new AlertDialog.Builder(app).setTitle("确认区间补数")
                        .setMessage("确认同步 " + startInt + " 至 " + endInt + "，" + scopeDesc + "？\n" + modeDesc)
                        .setNegativeButton("取消", null)
                        .setPositiveButton("确认发起", (d, w) -> send.run()));
            } else {
                send.run();
            }
        }));
    }

    private void refreshRangeStatus(LinearLayout statusCard) {
        long seq = ++rangePollSeq;
        if (statusCard.getChildCount() == 0) {
            statusCard.addView(app.hint("正在读取区间补数状态…"));
        }
        app.request(api -> api.get("/admin/api/collection/range"), job -> {
            if (seq != rangePollSeq) return;
            statusCard.removeAllViews();
            String jobId = job.optString("id", "");
            if (jobId.isBlank()) {
                statusCard.addView(app.hint("当前没有区间补数任务记录"));
                return;
            }
            String state = job.optString("state", "unknown");
            boolean active = List.of("queued", "running", "paused").contains(state);
            copyableBox(statusCard, "任务 ID", jobId);
            entry(statusCard, "状态", state + (job.optBoolean("stop_requested") ? "（已请求停止）" : ""), null);
            entry(statusCard, "区间", job.optInt("start") + " 至 " + job.optInt("end"), null);
            entry(statusCard, "进度", job.optInt("checked") + " / " + job.optInt("total")
                    + " · 失败 " + job.optInt("failed"), null);
            entry(statusCard, "停牌 / 无数据", job.optInt("suspended_count") + " / " + job.optInt("no_data_count"), null);
            String reason = message(job, "reason", "");
            if (!reason.isBlank()) statusCard.addView(app.hint("说明：" + reason));
            JSONArray failures = job.optJSONArray("failures");
            if (failures != null && failures.length() > 0) {
                StringBuilder sb = new StringBuilder();
                for (int i = 0; i < Math.min(failures.length(), 10); i++) sb.append("• ").append(failures.optString(i)).append('\n');
                statusCard.addView(app.hint("失败明细：\n" + sb.toString().trim()));
            }
            if (active && !job.optBoolean("stop_requested")) {
                buttonRow(statusCard, button(app, "停止区间任务", false, v -> app.showDialog(new AlertDialog.Builder(app)
                        .setTitle("停止区间补数？").setMessage("任务 ID：" + jobId + "\n已写入的数据将被保留。")
                        .setNegativeButton("取消", null)
                        .setPositiveButton("确认停止", (d, w) -> app.request(
                                api -> api.postAdmin("/admin/api/collection/range/stop", NativeApi.object("id", jobId)),
                                res -> { Toast.makeText(app, "已请求停止区间任务", Toast.LENGTH_SHORT).show(); refreshRangeStatus(statusCard); },
                                err -> show(app, "停止失败", NativeActivity.error(err)))))));
            }
            if (active) {
                long gen = app.currentGeneration();
                app.scheduleForScreen(gen, 5000L, () -> {
                    if (seq != rangePollSeq) return;
                    refreshRangeStatus(statusCard);
                });
            }
        }, err -> {
            if (seq != rangePollSeq) return;
            statusCard.removeAllViews();
            statusCard.addView(app.hint(NativeActivity.error(err)));
        });
    }

    private void pickDate(boolean isStart) {
        LocalDate d = isStart ? rangeStart : rangeEnd;
        DatePickerDialog picker = new DatePickerDialog(app, (pickerView, year, month, day) -> {
            LocalDate chosen = LocalDate.of(year, month + 1, day);
            if (isStart) rangeStart = chosen;
            else rangeEnd = chosen;
            settings.reopenCurrent();
        }, d.getYear(), d.getMonthValue() - 1, d.getDayOfMonth());
        app.trackDialog(picker);
        picker.show();
    }

    private static int toYmd(LocalDate date) {
        return date.getYear() * 10000 + date.getMonthValue() * 100 + date.getDayOfMonth();
    }
}
