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
        return "present".equals(value.optString("availability")) ? value.optString("value", "—") : "—";
    }

    static String symbol(JSONObject item) {
        JSONObject identity = at(item, "identity");
        String code = identity.optString("m_strInstrumentID");
        String exchange = identity.optString("m_strExchangeID");
        String result = code.isEmpty() ? identity.optString("wt_symbol") : exchange.isEmpty() ? code : code + "." + exchange;
        return result.isBlank() ? "证券未知" : result;
    }
}
