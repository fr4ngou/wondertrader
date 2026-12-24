package io.guanheng.android;

import org.junit.Test;

import java.util.List;
import java.util.Set;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

public class ParityLogicTest {
    @Test
    public void reordersWatchlistSafely() {
        List<String> base = List.of("510300.SH", "000001.SZ", "600519.SH");
        assertEquals(List.of("000001.SZ", "510300.SH", "600519.SH"), ParityLogic.moveSymbol(base, 1, 0));
        assertEquals(List.of("000001.SZ", "600519.SH", "510300.SH"), ParityLogic.moveSymbol(base, 0, 2));
        assertEquals(base, ParityLogic.moveSymbol(base, 1, 1));
        assertEquals(base, ParityLogic.moveSymbol(base, -1, 0));
        assertEquals(base, ParityLogic.moveSymbol(base, 0, 3));
    }

    @Test
    public void filtersSupportedChartPeriodsByCapabilities() {
        assertEquals(List.of("trace", "1m", "5m", "1d", "1w", "1mo"),
                ParityLogic.supportedChartPeriods(List.of("1m", "5m"), List.of("1d", "1w", "1mo")));
        assertEquals(List.of("trace", "1m", "1d", "1w", "1mo"),
                ParityLogic.supportedChartPeriods(List.of("1m"), List.of("1d", "1w", "1mo")));
        assertEquals(List.of("trace", "1m", "5m"),
                ParityLogic.supportedChartPeriods(List.of("1m", "5m"), List.of()));
        assertEquals(List.of("trace", "1m", "5m", "1d", "1w"),
                ParityLogic.supportedChartPeriods(null, null));
    }

    @Test
    public void matchesAttributionOnlyWhenUnambiguous() {
        ParityLogic.AttributionIndex index = ParityLogic.buildAttributionIndex(List.of(
                new ParityLogic.AttributionRecord("run-a", "510300.SH", "ord-1", null),
                new ParityLogic.AttributionRecord("run-b", "510300.SH", "ord-2", "trd-1"),
                new ParityLogic.AttributionRecord("run-c", "510300.SH", "ord-2", "trd-2"),
                new ParityLogic.AttributionRecord("run-x", "000001.SZ", "ord-9", null),
                new ParityLogic.AttributionRecord("run-y", "000001.SZ", "ord-9", null)
        ));
        assertEquals("run-a", index.match("510300.SH", "ord-1", "any", true));
        assertEquals("run-a", index.match("510300.sh", "ord-1", null, false));
        assertEquals("run-b", index.match("510300.SH", "ord-2", "trd-1", true));
        assertEquals("run-c", index.match("510300.SH", "ord-2", "trd-2", true));
        assertNull(index.match("510300.SH", "ord-2", null, false)); // ambiguous across orders
        assertNull(index.match("000001.SZ", "ord-9", null, true));  // ambiguous same order
        assertNull(index.match("600519.SH", "ord-1", null, false));
    }

    @Test
    public void validatesStrategyGroupsAndSchedules() {
        assertTrue(ParityLogic.isValidGroupName("CTA_Main-01.a"));
        assertTrue(ParityLogic.isValidGroupName("主力策略组-01"));
        assertTrue(ParityLogic.isValidGroupName("组合 2.0+Beta"));
        assertFalse(ParityLogic.isValidGroupName("   "));
        assertFalse(ParityLogic.isValidGroupName("bad/name"));
        assertFalse(ParityLogic.isValidGroupName("a".repeat(49)));
        assertTrue(ParityLogic.isValidMemberName("cta_01"));
        assertFalse(ParityLogic.isValidMemberName("1bad"));
        assertTrue(ParityLogic.isValidSchedule("0111110", "09:15", "15:10"));
        assertTrue(ParityLogic.isValidSchedule("0111110", null, null));
        assertFalse(ParityLogic.isValidSchedule("0000000", "09:15", "15:10"));
        assertFalse(ParityLogic.isValidSchedule("0111110", "15:10", "09:15"));
        assertFalse(ParityLogic.isValidSchedule("0111110", "25:00", null));
        String keyA = ParityLogic.operationStorageKey("https://a.example", "alice", "g1");
        String keyB = ParityLogic.operationStorageKey("https://b.example", "alice", "g1");
        assertFalse(keyA.equals(keyB));
    }

    @Test
    public void validatesArchiveTimeAndRangeBackfill() {
        assertNull(ParityLogic.validateArchiveTime("15:30"));
        assertNull(ParityLogic.validateArchiveTime("22:00"));
        assertNotNull(ParityLogic.validateArchiveTime("15:29"));
        assertNotNull(ParityLogic.validateArchiveTime("24:00"));

        assertNull(ParityLogic.validateRangeRequest(20261001, 20261031, List.of("510300.SH"), List.of("m1", "d1"), false));
        assertNull(ParityLogic.validateRangeRequest(20261001, 20261031, List.of(), List.of("d1"), true));
        assertNotNull(ParityLogic.validateRangeRequest(20261101, 20261031, List.of("510300.SH"), List.of("d1"), false));
        assertNotNull(ParityLogic.validateRangeRequest(20261001, 20261031, List.of("510300.SH"), List.of(), false));
        assertNotNull(ParityLogic.validateRangeRequest(20261001, 20261031, List.of("510300.SH"), List.of("d1"), true));
        assertNotNull(ParityLogic.validateRangeRequest(20261001, 20261031, List.of(), List.of("d1"), false));
        assertNotNull(ParityLogic.validateRangeRequest(20261001, 20261031, List.of("BAD"), List.of("d1"), false));
    }

    @Test
    public void validatesFiltersHexPasswordAndFilename() {
        assertFalse(ParityLogic.filtersChanged(Set.of("a"), Set.of("a"), Set.of(), Set.of(), Set.of("e"), Set.of("e")));
        assertTrue(ParityLogic.filtersChanged(Set.of("a"), Set.of("b"), Set.of(), Set.of(), Set.of(), Set.of()));
        assertTrue(ParityLogic.isValidHex("0123456789abcdef0123456789abcdef", 32));
        assertFalse(ParityLogic.isValidHex("0123456789ABCDEF0123456789ABCDEF", 32));
        assertFalse(ParityLogic.isValidHex("abc", 32));
        assertTrue(ParityLogic.isValidNewPassword("123456789012345"));
        assertFalse(ParityLogic.isValidNewPassword("short"));
        assertEquals("diag.zip", ParityLogic.safeFilename("attachment; filename=\"../dir/diag.zip\"", "fallback.zip"));
        assertEquals("fallback.zip", ParityLogic.safeFilename("attachment; filename=\"..\"", "fallback.zip"));

        assertEquals("read_only", ParityLogic.validExecutionMode("read_only"));
        assertEquals("local_paper", ParityLogic.validExecutionMode("local_paper"));
        assertEquals("qmt_counter", ParityLogic.validExecutionMode("qmt_counter"));
        assertEquals("", ParityLogic.validExecutionMode("null"));
        assertEquals("", ParityLogic.validExecutionMode(null));
        assertEquals("", ParityLogic.validExecutionMode("unknown"));

        assertTrue(ParityLogic.isSafeApiPath("/v1/ui/strategy-control?group_id=g1"));
        assertTrue(ParityLogic.isSafeApiPath("/admin/api/logs/web"));
        assertFalse(ParityLogic.isSafeApiPath("/v1/../admin/api/config"));
        assertFalse(ParityLogic.isSafeApiPath("/v1/ui/%2e%2e/secret"));
        assertFalse(ParityLogic.isSafeApiPath("/v1/ui/.%2E/secret"));
        assertFalse(ParityLogic.isSafeApiPath("/v1/ui/..\\secret"));
        assertFalse(ParityLogic.isSafeApiPath("/other/path"));
    }
}
