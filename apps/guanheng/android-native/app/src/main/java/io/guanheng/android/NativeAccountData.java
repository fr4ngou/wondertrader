package io.guanheng.android;

import org.json.JSONObject;

import static io.guanheng.android.NativePanels.at;

final class NativeAccountData {
    static JSONObject group(JSONObject account, String name) {
        return at(at(account, "groups"), name);
    }

    static double field(JSONObject row, String name) {
        JSONObject value = at(at(row, "fields"), name);
        return "present".equals(value.optString("availability")) ? value.optDouble("value") : Double.NaN;
    }

    static String fieldText(JSONObject row, String name) {
        JSONObject value = at(at(row, "fields"), name);
        return switch (value.optString("availability")) {
            case "present" -> value.isNull("value") ? "—" : value.optString("value", "—");
            case "invalid" -> "来源值无效";
            case "unknown" -> "未知";
            default -> "—";
        };
    }

    static String fieldRawValue(JSONObject row, String name) {
        JSONObject value = at(at(row, "fields"), name);
        return "present".equals(value.optString("availability")) && !value.isNull("value")
                ? value.optString("value", "") : "";
    }

    static String symbol(JSONObject item) {
        JSONObject identity = at(item, "identity");
        String code = identity.optString("m_strInstrumentID");
        String exchange = identity.optString("m_strExchangeID");
        String result = code.isEmpty() ? identity.optString("wt_symbol") : exchange.isEmpty() ? code : code + "." + exchange;
        return result.isBlank() ? "证券未知" : result;
    }

    static String brokerOrderId(JSONObject item) {
        return at(item, "identity").optString("m_strOrderSysID", "");
    }

    static String executionId(JSONObject item) {
        return at(item, "identity").optString("m_strTradeID", "");
    }

    static String normalizedOrderStatusLabel(String status) {
        return switch (status) {
            case "pending" -> "待报";
            case "accepted" -> "已报";
            case "partially_filled" -> "部分成交";
            case "filled" -> "已成交";
            case "cancel_pending" -> "撤单中";
            case "canceled" -> "已撤单";
            case "rejected" -> "已拒单";
            default -> "待核实";
        };
    }

    static String sourceLabel(JSONObject group, JSONObject topPublication) {
        JSONObject source = at(group, "source");
        String kind = NativeMarketData.message(source, "kind", "");
        String rawEnv = NativeMarketData.message(source, "environment", "");
        String env = switch (rawEnv) {
            case "simulation" -> "仿真";
            case "live" -> "实盘";
            default -> "";
        };
        String acctLabel = NativeMarketData.message(source, "account_label", "");
        String base = switch (kind) {
            case "qmt_proxy_observation" -> "QMT Proxy" + (env.isEmpty() ? "" : " · " + env);
            case "wt_native_observation" -> "WT 业务观察";
            case "qmt_shm_bound" -> "QMT 共享内存" + (acctLabel.isBlank() ? "" : " · " + acctLabel);
            case "qmt_http" -> "QMT HTTP" + (acctLabel.isBlank() ? "" : " · " + acctLabel);
            default -> env.isEmpty() ? "来源待核实" : env;
        };
        JSONObject pub = topPublication != null && topPublication.length() > 0 ? topPublication : at(group, "publication");
        String pubState = NativeMarketData.message(pub, "state", "");
        return pubState.isBlank() ? base : base + " · 发布状态:" + pubState;
    }
}
