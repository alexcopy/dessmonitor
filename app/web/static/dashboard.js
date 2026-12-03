/* dashboard.js — dessmonitor read-only architect dashboard
 *
 * PR 0038: Architect Dashboard and Analytics UI.
 * Implements short polling against the authenticated GET /control/state
 * endpoint with architect-inspired dark theme rendering.
 *
 * Rules:
 * - One request in flight maximum (AbortController)
 * - Recursive setTimeout scheduling (no setInterval)
 * - Timeout cleanup in all paths
 * - Cancellation on unload
 * - textContent only for all API values; no innerHTML for any API value
 * - No eval, localStorage, inline handlers
 * - No external resources
 */

(function () {
    "use strict";

    /* -----------------------------------------------------------------------
     * Constants
     * -----------------------------------------------------------------------
     */

    var POLL_NORMAL_MS = 5000;
    var POLL_OFFLINE_MS = 10000;
    var POLL_HIDDEN_MS = 30000;
    var REQUEST_TIMEOUT_MS = 10000;
    var STALE_THRESHOLD_MS = 15000;
    var OFFLINE_THRESHOLD_MS = 60000;
    var MAX_CONSECUTIVE_BACKOFF = 3;

    /* -----------------------------------------------------------------------
     * State
     * -----------------------------------------------------------------------
     */

    var connectionState = "connecting";
    var lastSuccessfulResponseTime = null;
    var lastSnapshot = null;
    var consecutiveFailures = 0;
    var currentAbortController = null;
    var pollTimeoutId = null;
    var staleTimerId = null;
    var offlineTimerId = null;

    /* -----------------------------------------------------------------------
     * DOM references
     * -----------------------------------------------------------------------
     */

    var dom = {};

    function cacheDom() {
        dom.navStatusBadge = document.getElementById("nav-status-badge");
        dom.dashboardAlert = document.getElementById("dashboard-alert");
        dom.alertText = document.getElementById("alert-text");
        dom.alertTime = document.getElementById("alert-time");
        dom.dashboardUnavailable = document.getElementById("dashboard-unavailable");
        dom.dashboardContent = document.getElementById("dashboard-content");
        dom.sourceIndicator = document.getElementById("source-indicator");
        dom.invFreshness = document.getElementById("inv-freshness");
        dom.invPowerSource = document.getElementById("inv-power-source");
        dom.invPowerSourceMeta = document.getElementById("inv-power-source-meta");
        dom.invOutputPriority = document.getElementById("inv-output-priority");
        dom.invOutputPriorityMeta = document.getElementById("inv-output-priority-meta");
        dom.invChargerSource = document.getElementById("inv-charger-source");
        dom.invChargerSourceMeta = document.getElementById("inv-charger-source-meta");
        dom.invGridSbuWarning = document.getElementById("inv-grid-sbu-warning");
        dom.dsPvPower = document.getElementById("ds-pv-power");
        dom.dsPvStatus = document.getElementById("ds-pv-status");
        dom.dsBatteryVoltage = document.getElementById("ds-battery-voltage");
        dom.dsBatterySub = document.getElementById("ds-battery-sub");
        dom.dsOutputVoltage = document.getElementById("ds-output-voltage");
        dom.dsOutputPower = document.getElementById("ds-output-power");
        dom.dsLoadSub = document.getElementById("ds-load-sub");
        dom.dsAcInput = document.getElementById("ds-ac-input");
        dom.invDetailAcVoltage = document.getElementById("inv-detail-ac-voltage");
        dom.invDetailLoad = document.getElementById("inv-detail-load");
        dom.invDetailChg = document.getElementById("inv-detail-chg");
        dom.invDetailDis = document.getElementById("inv-detail-dis");
        dom.invTimestamp = document.getElementById("inv-timestamp");
        dom.socPct = document.getElementById("socPct");
        dom.socGaugeFill = document.getElementById("socGaugeFill");
        dom.miniPv = document.getElementById("mini-pv");
        dom.miniSoc = document.getElementById("mini-soc");
        dom.miniLoads = document.getElementById("mini-loads");
        dom.miniWatertemp = document.getElementById("mini-watertemp");
        dom.loadsTableBody = document.getElementById("loads-table-body");
        dom.loadsOnBadge = document.getElementById("loads-on-badge");
        dom.loadsOffBadge = document.getElementById("loads-off-badge");
        dom.loadsUnknownBadge = document.getElementById("loads-unknown-badge");
        dom.totalLoadWatts = document.getElementById("total-load-watts");
        dom.sensorsPanel = document.getElementById("sensors-panel");
        dom.footerInvTime = document.getElementById("footer-inv-time");
        dom.footerAcIn = document.getElementById("footer-ac-in");
        dom.footerLoad = document.getElementById("footer-load");
        dom.footerDis = document.getElementById("footer-dis");
        dom.footerChg = document.getElementById("footer-chg");
        dom.footerUpdated = document.getElementById("footer-updated");
        /* Hidden compatibility elements */
        dom.connectionBadge = document.getElementById("connection-state-badge");
        dom.lastRefresh = document.getElementById("last-refresh");
        dom.summaryStatus = document.getElementById("summary-status");
        dom.summaryApiStatus = document.getElementById("summary-api-status");
        dom.summaryTotalLoads = document.getElementById("summary-total-loads");
        dom.summaryOnCount = document.getElementById("summary-on-count");
        dom.summaryOffCount = document.getElementById("summary-off-count");
        dom.summaryUnknownCount = document.getElementById("summary-unknown-count");
        dom.snapshotTimestamp = document.getElementById("snapshot-timestamp");
        dom.dsWorkingMode = document.getElementById("ds-working-mode");
        dom.dashboardWarnings = document.getElementById("dashboard-warnings");
        dom.warningsBody = document.getElementById("warnings-body");
        dom.startupResetBadge = document.getElementById("startup-reset-badge");
        dom.startupResetInfoText = document.getElementById("startup-reset-info-text");
        /* Winter intelligence diagnostic (read-only, Task 0079) */
        dom.winterPanel = document.getElementById("winter-diagnostics-panel");
        dom.winterDecision = document.getElementById("winter-decision");
        dom.winterFreshness = document.getElementById("winter-freshness");
        dom.winterSolar = document.getElementById("winter-solar");
        dom.winterCharging = document.getElementById("winter-charging");
        dom.winterReserve = document.getElementById("winter-reserve");
        dom.winterInterlock = document.getElementById("winter-interlock");
        dom.winterCoordination = document.getElementById("winter-coordination");
        dom.winterCoordinationProfile = document.getElementById("winter-coordination-profile");
        dom.winterOutputPriority = document.getElementById("winter-output-priority");
        dom.winterChargerState = document.getElementById("winter-charger-state");
        dom.winterChargePolicy = document.getElementById("winter-charge-policy");
        dom.winterCoordinationHistory = document.getElementById("winter-coordination-history");
        dom.winterCoordinationLockout = document.getElementById("winter-coordination-lockout");
        dom.winterLoopPhase = document.getElementById("winter-loop-phase");
        dom.winterLoopDesired = document.getElementById("winter-loop-desired");
        dom.winterLoopReadback = document.getElementById("winter-loop-readback");
        dom.winterLoopReason = document.getElementById("winter-loop-reason");
        dom.winterLoopLockout = document.getElementById("winter-loop-lockout");
        dom.winterLoopCommand = document.getElementById("winter-loop-command");
        dom.winterReceipt = document.getElementById("winter-receipt");
        dom.winterMeasurement = document.getElementById("winter-measurement");
        dom.winterPersistence = document.getElementById("winter-persistence");
        dom.winterLastEval = document.getElementById("winter-last-eval");
        dom.winterFailure = document.getElementById("winter-failure");
        dom.winterTelemetry = document.getElementById("winter-telemetry");
        dom.winterReasons = document.getElementById("winter-reasons");
        dom.winterCoordinationReasons = document.getElementById("winter-coordination-reasons");
        dom.winterMissing = document.getElementById("winter-missing");
        /* Detect if we are on the analytics page (no dashboard-content) */
        dom.isAnalyticsPage = !dom.dashboardContent;
    }

    /* -----------------------------------------------------------------------
     * Connection state machine
     * -----------------------------------------------------------------------
     */

    var STATE_LABELS = {
        connecting: "Connecting\u2026",
        online: "OK",
        stale: "Stale",
        degraded: "Degraded",
        offline: "Offline"
    };

    var STATE_CLASSES = {
        connecting: "degraded",
        online: "ok",
        stale: "degraded",
        degraded: "degraded",
        offline: "error"
    };

    function setConnectionState(newState) {
        if (connectionState === newState) { return; }
        connectionState = newState;
        if (newState !== "online" && window.dmNavHealth) window.dmNavHealth.update(null, true);
        if (dom.connectionBadge) {
            dom.connectionBadge.textContent = STATE_LABELS[newState] || newState;
        }
        if (dom.dashboardContent) {
            if (newState === "stale" || newState === "offline") {
                dom.dashboardContent.classList.add("is-stale-data");
            } else {
                dom.dashboardContent.classList.remove("is-stale-data");
            }
        }
    }

    /* -----------------------------------------------------------------------
     * Stale / offline timer management
     * -----------------------------------------------------------------------
     */

    function clearStaleTimers() {
        if (staleTimerId) { clearTimeout(staleTimerId); staleTimerId = null; }
        if (offlineTimerId) { clearTimeout(offlineTimerId); offlineTimerId = null; }
    }

    function startStaleTimers() {
        clearStaleTimers();
        staleTimerId = setTimeout(function () {
            if (connectionState === "online") { setConnectionState("stale"); }
        }, STALE_THRESHOLD_MS);
        offlineTimerId = setTimeout(function () {
            if (connectionState === "online" || connectionState === "stale") {
                setConnectionState("offline");
            }
        }, OFFLINE_THRESHOLD_MS);
    }

    /* -----------------------------------------------------------------------
     * Delay computation
     * -----------------------------------------------------------------------
     */

    function computeDelay() {
        if (document.hidden) { return POLL_HIDDEN_MS; }
        if (connectionState === "offline") { return POLL_OFFLINE_MS; }
        if (consecutiveFailures >= MAX_CONSECUTIVE_BACKOFF) { return POLL_OFFLINE_MS; }
        return POLL_NORMAL_MS;
    }

    /* -----------------------------------------------------------------------
     * Formatting helpers
     * -----------------------------------------------------------------------
     */

    function safeText(value) {
        if (value === null || value === undefined || value === "") { return "-"; }
        return String(value);
    }

    function formatCompact(val, unit) {
        if (val === null || val === undefined) { return "N/A"; }
        if (unit) { return String(val) + " " + unit; }
        return String(val);
    }

    function formatTimestamp(isoString) {
        if (!isoString || isoString === "" || isoString === "-") { return "-"; }
        try {
            var d = new Date(isoString);
            if (isNaN(d.getTime())) { return "-"; }
            return d.toLocaleString();
        } catch (e) { return "-"; }
    }

    function formatLondonTimestamp(isoString) {
        if (!isoString || isoString === "" || isoString === "-") { return "N/A"; }
        try {
            var d = new Date(isoString);
            if (isNaN(d.getTime())) { return "N/A"; }
            return d.toLocaleString("en-GB", { timeZone: "Europe/London" });
        } catch (e) { return "N/A"; }
    }

    /* -----------------------------------------------------------------------
     * Source indicator derivation
     * -----------------------------------------------------------------------
     */

    var INVERTER_MODES = {
        "Battery Mode": true, "PV Mode": true, "Invert Mode": true,
        "Power Saving Mode": true, "Standby Mode": true, "Bypass Mode": true
    };

    function getSourceState(inverter) {
        if (!inverter || !Array.isArray(inverter) || inverter.length === 0) { return "unknown"; }
        var inv = inverter[0];
        if (!inv || typeof inv !== "object") { return "unknown"; }
        var wm = inv.working_mode;
        if (!wm || wm === "") { return "unknown"; }
        if (wm === "Line Mode") { return "mains"; }
        if (wm === "Fault Mode") { return "fault"; }
        if (INVERTER_MODES[wm]) { return "inverter"; }
        return "unknown";
    }

    var SOURCE_LABELS = {
        inverter: "\u2600 Inverter",
        mains: "\u26A1 Mains",
        fault: "\u26A0 Fault",
        unknown: "\u2014 N/A"
    };

    var SOURCE_CLASSES = {
        inverter: "dm-badge ok",
        mains: "dm-badge degraded",
        fault: "dm-badge error",
        unknown: "dm-badge"
    };

    function renderSourceIndicator(snapshot) {
        if (!snapshot || !snapshot.inverter) { return; }
        var state = getSourceState(snapshot.inverter);
        if (dom.sourceIndicator) {
            var latest = snapshot.inverter[0];
            var received = latest && (latest.observed_at || latest.received_at);
            var stamp = received ? new Date(received).getTime() : NaN;
            var tooOld = !isFinite(stamp) || Date.now() - stamp > 900 * 1000;
            dom.sourceIndicator.textContent = tooOld && state !== "unknown"
                ? "Last reported: " + SOURCE_LABELS[state] + " (stale)"
                : SOURCE_LABELS[state] || "\u2014 N/A";
            dom.sourceIndicator.className = tooOld ? "dm-badge degraded" : (SOURCE_CLASSES[state] || "dm-badge");
        }
    }

    /* -----------------------------------------------------------------------
     * Inverter freshness
     * -----------------------------------------------------------------------
     */

    function computeInverterFreshness(observedAtStr) {
        if (!observedAtStr || observedAtStr === "") { return "unavailable"; }
        try {
            var obsTime = new Date(observedAtStr).getTime();
            if (isNaN(obsTime)) { return "unavailable"; }
            var ageSeconds = (Date.now() - obsTime) / 1000;
            // Browser refresh is independent from the ~300 s DESS receipt cadence.
            if (ageSeconds <= 420) { return "fresh"; }
            if (ageSeconds <= 900) { return "stale"; }
            return "unavailable";
        } catch (e) { return "unavailable"; }
    }

    function renderInverterFreshness(snapshot) {
        if (!snapshot) { return; }
        var inverter = snapshot.inverter;
        if (!Array.isArray(inverter) || inverter.length === 0) {
            if (dom.invFreshness) { dom.invFreshness.textContent = "unavailable"; dom.invFreshness.className = "dm-badge"; }
            return;
        }
        var inv = inverter[0];
        if (!inv || typeof inv !== "object") {
            if (dom.invFreshness) { dom.invFreshness.textContent = "unavailable"; dom.invFreshness.className = "dm-badge"; }
            return;
        }
        /* Device measurement time is unverified; fall back to DESS receipt time, labelled as such. */
        var receiptOnly = !inv.observed_at && !!inv.received_at;
        var state = computeInverterFreshness(inv.observed_at || inv.received_at);
        var labels = receiptOnly
            ? { fresh: "receipt fresh", stale: "receipt stale", unavailable: "unavailable" }
            : { fresh: "fresh", stale: "stale", unavailable: "unavailable" };
        var classes = { fresh: "dm-badge ok", stale: "dm-badge degraded", unavailable: "dm-badge" };
        if (dom.invFreshness) {
            dom.invFreshness.textContent = labels[state] || "unavailable";
            dom.invFreshness.className = classes[state] || "dm-badge";
        }
    }

    /* Presentation age only. DESS itself is polled every ~300 s; a 5 s browser
     * refresh is NOT a new DESS observation. No controller limits are changed. */
    var DESS_RECEIPT_CURRENT_SECONDS = 420;
    var DESS_RECEIPT_AGED_SECONDS = 900;

    function normalizeOutputPriority(value) {
        if (typeof value !== "string" || !value.trim()) return null;
        var normalized = value.trim().toLowerCase().replace(/[_-]/g, " ");
        if (["unknown", "unverified", "none", "unavailable", "not attached"].indexOf(normalized) >= 0) return null;
        if (["utility", "utility first", "uti", "grid first"].indexOf(normalized) >= 0) return "Utility";
        if (["sbu", "solar battery utility"].indexOf(normalized) >= 0) return "SBU";
        return value.trim().slice(0, 48);
    }

    function normalizeChargerPriority(value) {
        if (typeof value !== "string" || !value.trim()) return null;
        var normalized = value.trim().toLowerCase().replace(/[_-]/g, " ");
        if (["unknown", "unverified", "none", "unavailable", "not attached"].indexOf(normalized) >= 0) return null;
        if (["solar only", "only solar"].indexOf(normalized) >= 0) return "Solar only";
        if (["solar and mains", "solar and utility", "solar + mains", "solar + utility"].indexOf(normalized) >= 0)
            return "Solar + mains";
        if (["solar priority", "solar first"].indexOf(normalized) >= 0) return "Solar priority";
        return value.trim().slice(0, 48);
    }

    function inverterReadbackState(value, verified, observedAt, context) {
        if (!value) return {value: "Unknown", meta: "No reported value", fresh: false, verified: false};
        var prefix = verified ? "Verified setting readback" : (context || "DESS reported, not verified");
        if (!observedAt) return {value: value, meta: prefix + " · time unavailable", fresh: false, verified: false};
        var stamp = new Date(observedAt).getTime();
        var age = (Date.now() - stamp) / 1000;
        if (!isFinite(stamp) || age < -30)
            return {value: value, meta: prefix + " · invalid receipt time", fresh: false, verified: false};
        var updated = new Date(stamp).toLocaleTimeString("en-GB", {timeZone: "Europe/London"});
        var ageLabel = " · last receipt/read " + updated;
        if (age > DESS_RECEIPT_AGED_SECONDS)
            return {value: value, meta: "STALE last reported · " + prefix + ageLabel, fresh: false, verified: false};
        if (age > DESS_RECEIPT_CURRENT_SECONDS)
            return {value: value, meta: "Aging (waiting for DESS) · " + prefix + ageLabel, fresh: false, verified: false};
        return {value: value, meta: prefix + ageLabel, fresh: true, verified: !!verified};
    }

    function chooseSetting(verifiedValue, isVerified, verifiedAt, reportedValue, reportedAt) {
        var confirmed = inverterReadbackState(verifiedValue, isVerified, verifiedAt, "Unverified setting");
        if (confirmed.fresh && confirmed.verified) return confirmed;
        // Prefer the latest directly reported DESS setting over an old, no-longer-current readback.
        if (reportedValue) return inverterReadbackState(reportedValue, false, reportedAt, "DESS reported; not a verified readback");
        if (verifiedValue) return confirmed;
        return inverterReadbackState(null, false, null);
    }

    function renderInverterOperatingStatus(snapshot) {
        var inverter = snapshot && Array.isArray(snapshot.inverter) ? snapshot.inverter[0] : null;
        var winter = snapshot && snapshot.winter_diagnostics;
        var coordination = winter && winter.status === "ok" && winter.coordination
            && typeof winter.coordination === "object" ? winter.coordination : null;
        var mode = inverter && inverter.working_mode;
        var source = mode === "Line Mode" ? "Mains"
            : mode === "Invert Mode" || mode === "Battery Mode" || mode === "PV Mode" ? "Inverter"
            : mode === "Fault Mode" ? "Fault" : "Unknown";
        var sourceAt = inverter && (inverter.observed_at || inverter.received_at);
        var sourceStatus = inverterReadbackState(source === "Unknown" ? null : source,
            false, sourceAt, "DESS-reported operating mode");

        // A working mode is an observation, not Output Priority. Winter evaluation
        // may be blocked while DESS still reports the raw charger/output settings.
        var outputRaw = coordination && (coordination.loop_output_readback || coordination.reported_output_priority);
        var outputVerified = !!(coordination && (coordination.loop_output_readback
            ? outputRaw !== "UNVERIFIED" && !!coordination.loop_output_readback_at
            : coordination.output_priority_quality === "verified_readback" && !!coordination.received_at));
        var outputAt = coordination && (coordination.loop_output_readback_at || coordination.received_at);
        var output = chooseSetting(normalizeOutputPriority(outputRaw), outputVerified, outputAt,
            normalizeOutputPriority(inverter && inverter.output_priority), sourceAt);

        var chargerRaw = coordination && (coordination.loop_charger_readback || coordination.charger_state);
        var chargerVerified = !!(coordination && (coordination.loop_charger_readback
            ? chargerRaw !== "UNVERIFIED" && !!coordination.loop_charger_readback_at
            : coordination.charger_provenance === "DEVICE_READBACK" && !!coordination.received_at));
        var chargerAt = coordination && (coordination.loop_charger_readback_at || coordination.received_at);
        var charger = chooseSetting(normalizeChargerPriority(chargerRaw), chargerVerified, chargerAt,
            normalizeChargerPriority(inverter && inverter.charger_priority), sourceAt);

        if (dom.invPowerSource) dom.invPowerSource.textContent = sourceStatus.value;
        if (dom.invPowerSourceMeta) dom.invPowerSourceMeta.textContent = sourceStatus.meta;
        if (dom.invOutputPriority) dom.invOutputPriority.textContent = output.value;
        if (dom.invOutputPriorityMeta) dom.invOutputPriorityMeta.textContent = output.meta;
        if (dom.invChargerSource) dom.invChargerSource.textContent = charger.value;
        if (dom.invChargerSourceMeta) dom.invChargerSourceMeta.textContent = charger.meta;
        var automation = document.getElementById("inv-automation-status");
        var automationMeta = document.getElementById("inv-automation-meta");
        var attached = inverter && inverter.coordination_attached;
        var sbuEnabled = inverter && inverter.sbu_trial_enabled;
        if (automation) automation.textContent = attached === false ? "Not attached"
            : attached === true && sbuEnabled === false ? "SBU trials OFF"
            : attached === true && sbuEnabled === true ? "Authorized (gated)" : "Unknown";
        if (automationMeta) automationMeta.textContent = attached === false
            ? "Coordination loop inactive; no automatic SBU trial"
            : attached === true && sbuEnabled === false ? "Coordination attached; live SBU trial disabled"
            : attached === true && sbuEnabled === true ? "Safety gates and live readbacks still required"
            : "Runtime attachment status unavailable";

        if (dom.invGridSbuWarning) {
            var conflict = output.fresh && charger.fresh && output.value === "SBU" && charger.value === "Solar + mains";
            dom.invGridSbuWarning.classList.toggle("is-hidden", !conflict);
            if (conflict) dom.invGridSbuWarning.textContent = output.verified && charger.verified
                ? "Warning: verified Solar + mains + SBU configuration conflict."
                : "Possible conflict: DESS reports Solar + mains + SBU; settings are not fully verified.";
        }
    }

    /* -----------------------------------------------------------------------
     * SOC semicircle gauge (SVG)
     * -----------------------------------------------------------------------
     */

    function renderSocGauge(soc) {
        if (!dom.socGaugeFill || !dom.socPct) { return; }
        if (soc === null || soc === undefined) {
            dom.socPct.textContent = "\u2014";
            dom.socPct.style.color = "var(--text-dim)";
            dom.socGaugeFill.setAttribute("d", "M 11 70 A 54 54 0 0 1 11 70");
            dom.socGaugeFill.setAttribute("stroke", "#30363d");
            return;
        }
        var pct = Math.max(0, Math.min(100, soc));
        dom.socPct.textContent = Math.round(pct) + "%";
        /* Color gradient: red -> amber -> green */
        if (pct <= 30) {
            dom.socPct.style.color = "var(--red)";
            dom.socGaugeFill.setAttribute("stroke", "#ff3860");
        } else if (pct <= 60) {
            dom.socPct.style.color = "var(--amber)";
            dom.socGaugeFill.setAttribute("stroke", "#f5a623");
        } else {
            dom.socPct.style.color = "var(--green)";
            dom.socGaugeFill.setAttribute("stroke", "#23d160");
        }
        /* Arc: startAngle=PI, endAngle=PI + (soc/100)*PI */
        var angle = (pct / 100) * Math.PI;
        var cx = 65, cy = 70, r = 54;
        var startAngle = Math.PI;
        var endAngle = Math.PI + angle;
        var x1 = cx + r * Math.cos(startAngle);
        var y1 = cy + r * Math.sin(startAngle);
        var x2 = cx + r * Math.cos(endAngle);
        var y2 = cy + r * Math.sin(endAngle);
        var largeArc = angle > Math.PI ? 1 : 0;
        dom.socGaugeFill.setAttribute("d",
            "M " + x1.toFixed(1) + " " + y1.toFixed(1) +
            " A " + r + " " + r + " 0 " + largeArc + " 1 " + x2.toFixed(1) + " " + y2.toFixed(1)
        );
    }

    /* -----------------------------------------------------------------------
     * Operator summary (inverter hero metrics)
     * -----------------------------------------------------------------------
     */

    function renderOperatorSummary(snapshot) {
        if (!snapshot) { return; }
        var inverter = snapshot.inverter;
        if (!Array.isArray(inverter) || inverter.length === 0) {
            setInverterNA();
            return;
        }
        var inv = inverter[0];
        if (!inv || typeof inv !== "object") { setInverterNA(); return; }

        /* PV Power */
        if (dom.dsPvPower) {
            dom.dsPvPower.textContent = formatCompact(inv.pv_total_power, "");
        }
        if (dom.dsPvStatus && inv.pv_total_power !== null && inv.pv_total_power !== undefined) {
            dom.dsPvStatus.textContent = inv.pv_total_power > 0 ? "\u25B2 Generating" : "\u2014 Idle";
        } else if (dom.dsPvStatus) {
            dom.dsPvStatus.textContent = "\u2014";
        }

        /* Battery Voltage */
        if (dom.dsBatteryVoltage) {
            dom.dsBatteryVoltage.textContent = formatCompact(inv.battery_voltage, "");
        }
        if (dom.dsBatterySub) {
            var dis = inv.battery_current_dis;
            var chg = inv.battery_current_chg;
            if (dis !== null && dis !== undefined && dis > 0) {
                dom.dsBatterySub.textContent = "Discharging " + dis + "A";
            } else if (chg !== null && chg !== undefined && chg > 0) {
                dom.dsBatterySub.textContent = "Charging " + chg + "A";
            } else {
                dom.dsBatterySub.textContent = "\u2014";
            }
        }

        /* Output Voltage */
        if (dom.dsOutputVoltage) {
            dom.dsOutputVoltage.textContent = formatCompact(inv.output_voltage, "");
        }

        /* Output Power */
        if (dom.dsOutputPower) {
            dom.dsOutputPower.textContent = formatCompact(inv.output_power, "");
        }

        /* AC Input */
        if (dom.dsAcInput) {
            dom.dsAcInput.textContent = formatCompact(inv.ac_input_voltage, "");
        }

        /* Load percentage */
        if (dom.invDetailLoad) {
            dom.invDetailLoad.textContent = formatCompact(inv.ac_output_load, "%");
        }
        if (dom.dsLoadSub) {
            var loadPct = inv.ac_output_load;
            if (loadPct !== null && loadPct !== undefined) {
                dom.dsLoadSub.textContent = "Load: " + loadPct + "%";
            } else {
                dom.dsLoadSub.textContent = "\u2014";
            }
        }

        /* Detail row */
        if (dom.invDetailAcVoltage) {
            dom.invDetailAcVoltage.textContent = formatCompact(inv.ac_input_voltage, "V");
        }
        if (dom.invDetailChg) {
            dom.invDetailChg.textContent = formatCompact(inv.battery_current_chg, "A");
        }
        if (dom.invDetailDis) {
            dom.invDetailDis.textContent = formatCompact(inv.battery_current_dis, "A");
        }

        /* Inverter timestamp */
        if (dom.invTimestamp) {
            dom.invTimestamp.textContent = formatLondonTimestamp(inv.observed_at || inv.received_at);
            dom.invTimestamp.title = inv.observed_at ? "Device observation time"
                : "DESS response receipt time; device measurement time unverified";
        }

        /* SOC gauge */
        renderSocGauge(inv.battery_soc);

        /* Mini stat cards */
        if (dom.miniPv) {
            dom.miniPv.textContent = formatCompact(inv.pv_total_power, "W");
        }
        if (dom.miniSoc) {
            dom.miniSoc.textContent = inv.battery_soc !== null && inv.battery_soc !== undefined
                ? Math.round(inv.battery_soc) + "%" : "\u2014";
        }

        /* Footer bar */
        if (dom.footerInvTime) {
            dom.footerInvTime.textContent = formatLondonTimestamp(inv.observed_at || inv.received_at);
        }
        if (dom.footerAcIn) {
            dom.footerAcIn.textContent = formatCompact(inv.ac_input_voltage, "V");
        }
        if (dom.footerLoad) {
            dom.footerLoad.textContent = formatCompact(inv.ac_output_load, "%");
        }
        if (dom.footerDis) {
            dom.footerDis.textContent = formatCompact(inv.battery_current_dis, "A");
        }
        if (dom.footerChg) {
            dom.footerChg.textContent = formatCompact(inv.battery_current_chg, "A");
        }
    }

    function setInverterNA() {
        if (dom.dsPvPower) dom.dsPvPower.textContent = "N/A";
        if (dom.dsBatteryVoltage) dom.dsBatteryVoltage.textContent = "N/A";
        if (dom.dsOutputVoltage) dom.dsOutputVoltage.textContent = "N/A";
        if (dom.dsOutputPower) dom.dsOutputPower.textContent = "N/A";
        if (dom.dsAcInput) dom.dsAcInput.textContent = "N/A";
        if (dom.invDetailAcVoltage) dom.invDetailAcVoltage.textContent = "N/A";
        if (dom.invDetailLoad) dom.invDetailLoad.textContent = "N/A";
        if (dom.invDetailChg) dom.invDetailChg.textContent = "N/A";
        if (dom.invDetailDis) dom.invDetailDis.textContent = "N/A";
        if (dom.invTimestamp) dom.invTimestamp.textContent = "N/A";
        if (dom.invFreshness) { dom.invFreshness.textContent = "unavailable"; dom.invFreshness.className = "dm-badge"; }
        renderSocGauge(null);
        if (dom.miniPv) dom.miniPv.textContent = "\u2014";
        if (dom.miniSoc) dom.miniSoc.textContent = "\u2014";
    }

    /* -----------------------------------------------------------------------
     * Alert strip
     * -----------------------------------------------------------------------
     */

    function renderAlertStrip(data) {
        if (!dom.dashboardAlert) { return; }
        var apiStatus = (data && data.status) ? String(data.status) : "";
        if (apiStatus === "blocked") {
            dom.dashboardAlert.classList.remove("hidden");
            if (dom.alertText) {
                dom.alertText.textContent = "Control state blocked — API reporting " + apiStatus + " state";
            }
            if (dom.alertTime && data.snapshot && data.snapshot.created_at) {
                dom.alertTime.textContent = "Snapshot: " + formatTimestamp(data.snapshot.created_at);
            }
        } else {
            dom.dashboardAlert.classList.add("hidden");
        }
    }

    /* -----------------------------------------------------------------------
     * Loads table
     * -----------------------------------------------------------------------
     */

    function renderLoadsTable(snapshot) {
        if (!dom.loadsTableBody) { return; }
        var loads = snapshot.loads;
        if (!Array.isArray(loads) || loads.length === 0) {
            dom.loadsTableBody.textContent = "";
            var emptyRow = document.createElement("tr");
            var emptyCell = document.createElement("td");
            emptyCell.colSpan = 5;
            emptyCell.style.textAlign = 'center'; emptyCell.style.color = 'var(--text-dim)';
            emptyCell.textContent = "No loads available";
            emptyRow.appendChild(emptyCell);
            dom.loadsTableBody.appendChild(emptyRow);
            if (dom.loadsOnBadge) dom.loadsOnBadge.textContent = "0 ON";
            if (dom.loadsOffBadge) dom.loadsOffBadge.textContent = "0 OFF";
            if (dom.loadsUnknownBadge) dom.loadsUnknownBadge.textContent = "0 UNK";
            if (dom.totalLoadWatts) dom.totalLoadWatts.textContent = "\u2014";
            if (dom.miniLoads) dom.miniLoads.textContent = "0 / 0";
            return;
        }

        dom.loadsTableBody.textContent = "";
        var onCount = 0, offCount = 0, unknownCount = 0;
        var totalActiveW = 0;
        var deviceEnergyMap = window._deviceEnergyToday || {};

        for (var i = 0; i < loads.length; i++) {
            var load = loads[i];
            if (!load || typeof load !== "object") { continue; }
            var displayName = safeText(load.display_name);
            var currentlyOn = load.currently_on;
            var configuredWatts = load.configured_load_watts || 0;
            var observedPowerW = (load.observed_power_w != null) ? load.observed_power_w : null;
            var isLifeSupport = load.is_life_support === true;
            var freshness = load.freshness || "";
            var isStale = (freshness === "stale");
            var effective = effectiveLoadState(load);
            /* Only confirmed states count; offline/unknown never count as ON or OFF. */
            var confirmedOn = effective.state === "on";

            if (confirmedOn) { onCount++; totalActiveW += (observedPowerW !== null ? observedPowerW : configuredWatts); }
            else if (effective.state === "off") { offCount++; }
            else { unknownCount++; }

            var tr = document.createElement("tr");
            tr.className = "dm-load-row";
            if (isStale) { tr.classList.add("is-stale-row"); }
            tr.dataset.deviceId = load.load_id || load.display_name || "";
            tr.dataset.deviceName = load.display_name || "Device";

            /* Device Name */
            var tdName = document.createElement("td");
            var nameSpan = document.createElement("span");
            nameSpan.className = "dm-device-name";
            nameSpan.textContent = displayName;
            tdName.appendChild(nameSpan);

            /* Freshness dot + age */
            var observedAt = load.observed_at || null;
            var ageSeconds = null;
            if (observedAt) {
                try {
                    ageSeconds = Math.floor((Date.now() - new Date(observedAt).getTime()) / 1000);
                } catch(e) {}
            }
            if (ageSeconds !== null) {
                var ageDot = document.createElement("span");
                ageDot.className = "dm-obs-dot";
                var ageText = ageSeconds < 60
                    ? ageSeconds + "s ago"
                    : ageSeconds < 3600
                        ? Math.floor(ageSeconds/60) + "m ago"
                        : Math.floor(ageSeconds/3600) + "h ago";
                if (ageSeconds < 30) {
                    ageDot.classList.add("fresh");
                } else if (ageSeconds < 120) {
                    ageDot.classList.add("stale");
                } else {
                    ageDot.classList.add("old");
                }
                ageDot.title = "Last observed: " + ageText + " (" + observedAt + ")";
                tdName.appendChild(document.createTextNode(" "));
                tdName.appendChild(ageDot);
            }
            if (isLifeSupport) {
                tdName.appendChild(document.createTextNode(" "));
                var lsTag = document.createElement("span");
                lsTag.className = "tag is-life-support";
                lsTag.textContent = "Life Support";
                tdName.appendChild(lsTag);
            }
            if (isStale) {
                tdName.appendChild(document.createTextNode(" "));
                var staleSpan = document.createElement("span");
                staleSpan.className = "dm-badge degraded";
                staleSpan.style.fontSize = '0.6rem'; staleSpan.style.padding = '0.1rem 0.3rem';
                staleSpan.textContent = "stale";
                staleSpan.title = "Observation is stale";
                tdName.appendChild(staleSpan);
            }
            /* Description */
            var descSpan = document.createElement("div");
            descSpan.className = "dm-device-desc";
            descSpan.textContent = (load.description || "\u2014");
            tdName.appendChild(descSpan);
            tr.appendChild(tdName);

            /* State */
            var tdState = document.createElement("td");
            if (effective.state === "offline" || effective.state === "unknown") {
                tr.dataset.currentState = "unknown";
                tr.dataset.effectiveState = effective.state;
                var unkSpan = document.createElement("span");
                unkSpan.className = "dm-state-unknown";
                var dotUnk = document.createElement("span");
                dotUnk.className = "dm-state-dot unknown";
                unkSpan.appendChild(dotUnk);
                unkSpan.appendChild(document.createTextNode(effective.state === "offline" ? "OFFLINE" : "UNKNOWN"));
                unkSpan.title = effective.reason;
                tdState.appendChild(unkSpan);
                if (effective.lastKnown !== null) {
                    var lastDiv = document.createElement("div");
                    lastDiv.className = "dm-last-known";
                    var age = formatAge(effective.lastKnownAt);
                    lastDiv.textContent = "last known " + effective.lastKnown.toUpperCase() + (age ? " \u00b7 " + age : "");
                    if (effective.lastKnownAt) { lastDiv.title = "Last observation: " + effective.lastKnownAt; }
                    tdState.appendChild(lastDiv);
                }
            } else if (currentlyOn === true) {
                tr.dataset.currentState = "on";
                var onSpan = document.createElement("span");
                onSpan.className = "dm-state-on";
                var dotOn = document.createElement("span");
                dotOn.className = "dm-state-dot on";
                onSpan.appendChild(dotOn);
                onSpan.appendChild(document.createTextNode("ON"));
                tdState.appendChild(onSpan);
            } else if (currentlyOn === false) {
                tr.dataset.currentState = "off";
                var offSpan = document.createElement("span");
                offSpan.className = "dm-state-off";
                var dotOff = document.createElement("span");
                dotOff.className = "dm-state-dot off";
                offSpan.appendChild(dotOff);
                offSpan.appendChild(document.createTextNode("OFF"));
                tdState.appendChild(offSpan);
            } else {
                tr.dataset.currentState = "unknown";
                tdState.textContent = "\u2014";
                tdState.title = effective.reason;
                tdState.style.color = "var(--text-dim)";
            }
            tr.appendChild(tdState);

            /* Power */
            var tdPower = document.createElement("td");
            var wattSpan = document.createElement("div");
            wattSpan.className = "dm-watt";
            if (observedPowerW !== null) {
                wattSpan.textContent = observedPowerW.toFixed(1) + " W";
                wattSpan.title = "Real power from device";
                if (confirmedOn && observedPowerW < configuredWatts * 0.1) {
                    wattSpan.classList.add("dm-watt-idle");
                }
            } else {
                wattSpan.textContent = configuredWatts + " W";
                wattSpan.classList.add("dm-watt-config");
                wattSpan.title = "Configured power (no real data)";
            }
            if (!confirmedOn) { wattSpan.classList.add("dm-watt-off"); }
            tdPower.appendChild(wattSpan);
            var barW = (observedPowerW !== null) ? observedPowerW : configuredWatts;
            if (confirmedOn && barW > 0) {
                var wattBar = document.createElement("div");
                wattBar.className = "dm-watt-bar";
                var wattFill = document.createElement("div");
                wattFill.className = "dm-watt-bar-fill";
                var maxW = 2000;
                var pctW = Math.min(100, (barW / maxW) * 100);
                wattFill.style.width = pctW + "%";
                if (observedPowerW !== null && observedPowerW < configuredWatts * 0.1) {
                    wattFill.classList.add("dm-watt-bar-idle");
                }
                wattBar.appendChild(wattFill);
                tdPower.appendChild(wattBar);
            }
            if (configuredWatts > 0 && observedPowerW !== null) {
                var cfgNote = document.createElement("div");
                cfgNote.className = "dm-watt-cfg";
                cfgNote.textContent = "cfg: " + configuredWatts + " W";
                tdPower.appendChild(cfgNote);
            }
            tr.appendChild(tdPower);

            /* Today energy — Calc only (Meter unreliable due to pod restarts) */
            var devKey = (load.display_name || "").toLowerCase();
            var devEnergy = deviceEnergyMap[devKey];
            var configW = load.configured_load_watts || 0;
            var tdToday = document.createElement("td");
            tdToday.className = "dm-mono";
            if (devEnergy != null) {
                var onHours = devEnergy.on_hours || 0;
                var calcWh = devEnergy.avg_power_w
                    ? devEnergy.avg_power_w * onHours
                    : onHours * configW;
                if (calcWh > 0) {
                    tdToday.textContent = (calcWh / 1000).toFixed(2) + " kWh";
                    if (devEnergy.avg_power_w) {
                        tdToday.title = "avg " + devEnergy.avg_power_w.toFixed(0) + "W x " + onHours.toFixed(1) + "h (real power)";
                        tdToday.style.color = "var(--green)";
                    } else {
                        tdToday.title = configW + "W (config) x " + onHours.toFixed(1) + "h (estimated)";
                        tdToday.style.color = "var(--text-dim)";
                    }
                } else {
                    tdToday.textContent = "—";
                }
            } else {
                tdToday.textContent = "—";
            }
            tr.appendChild(tdToday);

            /* Roles */
            var tdRoles = document.createElement("td");
            tdRoles.style.fontSize = '0.7rem'; tdRoles.style.color = 'var(--text-dim)'; tdRoles.style.fontFamily = 'var(--mono)';
            var roles = load.roles;
            if (Array.isArray(roles) && roles.length > 0) {
                tdRoles.textContent = roles.join(", ");
            } else {
                tdRoles.textContent = "\u2014";
            }
            tr.appendChild(tdRoles);

            dom.loadsTableBody.appendChild(tr);
        }

        /* Update badges */
        if (dom.loadsOnBadge) dom.loadsOnBadge.textContent = onCount + " ON";
        if (dom.loadsOffBadge) dom.loadsOffBadge.textContent = offCount + " OFF";
        if (dom.loadsUnknownBadge) dom.loadsUnknownBadge.textContent = unknownCount + " UNK";
        if (dom.totalLoadWatts) dom.totalLoadWatts.textContent = (Math.round(totalActiveW * 10) / 10) + " W";
        if (dom.totalLoadWatts) {
            dom.totalLoadWatts.title = unknownCount > 0
                ? "Confirmed ON loads only; " + unknownCount + " load(s) offline/unknown are excluded"
                : "Confirmed ON loads";
        }
        if (dom.miniLoads) dom.miniLoads.textContent = onCount + " / " + loads.length;

        /* Hidden compatibility fields */
        if (dom.summaryTotalLoads) dom.summaryTotalLoads.textContent = String(loads.length);
        if (dom.summaryOnCount) dom.summaryOnCount.textContent = String(onCount);
        if (dom.summaryOffCount) dom.summaryOffCount.textContent = String(offCount);
        if (dom.summaryUnknownCount) dom.summaryUnknownCount.textContent = String(unknownCount);
    }

    /* -----------------------------------------------------------------------
     * Effective load state (operator display)
     * -----------------------------------------------------------------------
     * A cached ON/OFF is only shown as the current state while the device is
     * communicating and its observation is current. Offline or unavailable
     * observations are shown as OFFLINE/UNKNOWN; the cached state is kept as
     * "last known" with its timestamp. UNKNOWN is never treated as OFF.
     */

    function effectiveLoadState(load) {
        var result = { state: "unknown", lastKnown: null, lastKnownAt: null, reason: "no observation" };
        if (!load || typeof load !== "object") { return result; }
        result.lastKnown = load.currently_on === true ? "on" : (load.currently_on === false ? "off" : null);
        result.lastKnownAt = load.observed_at || null;
        var communication = String(load.communication_status || "").toLowerCase();
        var freshness = String(load.freshness || "").toLowerCase();
        var status = String(load.status || "").toLowerCase();
        if (communication === "offline") {
            result.state = "offline";
            result.reason = "device offline";
        } else if (freshness === "unavailable" || status === "unavailable") {
            result.state = "unknown";
            result.reason = "observation unavailable";
        } else if (result.lastKnown === null) {
            result.state = "unknown";
            result.reason = "state not observed";
        } else {
            result.state = result.lastKnown;
            result.reason = "";
        }
        return result;
    }

    function formatAge(isoString) {
        if (!isoString) { return ""; }
        var t = new Date(isoString).getTime();
        if (isNaN(t)) { return ""; }
        var age = Math.max(0, Math.floor((Date.now() - t) / 1000));
        if (age < 60) { return age + "s ago"; }
        if (age < 3600) { return Math.floor(age / 60) + "m ago"; }
        if (age < 86400) { return Math.floor(age / 3600) + "h ago"; }
        return Math.floor(age / 86400) + "d ago";
    }

    /* -----------------------------------------------------------------------
     * System health (operator labels)
     * -----------------------------------------------------------------------
     * The API reports "degraded" whenever the optional control pipeline
     * (policy, proposal, safety gate, eligibility) is not attached to the
     * read-only snapshot. That is distinct from inverter telemetry health and
     * Tuya device communication, so the three are classified separately.
     * Safety-gate / eligibility BLOCKED and review-required are never
     * softened: they keep an error/warning badge.
     */

    var PIPELINE_REASON_LABELS = {
        "missing-policy-decision": "no policy decision",
        "missing-command-proposal": "no command proposal",
        "missing-safety-gate-result": "no safety-gate result",
        "missing-execution-eligibility": "no execution-eligibility result",
        "safety-gate-blocked": "safety gate BLOCKED",
        "execution-eligibility-blocked": "execution eligibility BLOCKED",
        "review-required": "operator review required"
    };

    function classifySystemHealth(data) {
        var snapshot = (data && typeof data === "object" && data.snapshot && typeof data.snapshot === "object")
            ? data.snapshot : {};
        var apiStatus = (data && data.status) ? String(data.status) : "";
        var codes = Array.isArray(snapshot.warnings) ? snapshot.warnings.map(String) : [];
        var has = function (code) { return codes.indexOf(code) >= 0; };

        var inv = Array.isArray(snapshot.inverter) && snapshot.inverter.length > 0 ? snapshot.inverter[0] : null;
        var inverter = (inv && typeof inv === "object")
            ? computeInverterFreshness(inv.observed_at || inv.received_at) : "unavailable";

        var loads = Array.isArray(snapshot.loads) ? snapshot.loads : [];
        var offline = 0, unknown = 0;
        for (var i = 0; i < loads.length; i++) {
            var effective = effectiveLoadState(loads[i]);
            if (effective.state === "offline") { offline++; } else if (effective.state === "unknown") { unknown++; }
        }
        var devices = { total: loads.length, offline: offline, unknown: unknown,
            reporting: loads.length - offline - unknown };

        var pipeline = "ready";
        if (has("safety-gate-blocked") || has("execution-eligibility-blocked")) { pipeline = "blocked"; }
        else if (has("review-required")) { pipeline = "review"; }
        else if (codes.some(function (c) { return c.indexOf("missing-") === 0; })) { pipeline = "not-attached"; }
        var pipelineReasons = codes.filter(function (c) { return PIPELINE_REASON_LABELS[c]; })
            .map(function (c) { return PIPELINE_REASON_LABELS[c]; });

        var badge;
        if (pipeline === "blocked") { badge = { label: "Blocked", cls: "error" }; }
        else if (inverter === "unavailable") { badge = { label: "No inverter data", cls: "error" }; }
        else if (inverter === "stale" || offline > 0 || unknown > 0 || pipeline === "review") {
            badge = { label: "Degraded", cls: "degraded" };
        } else if (apiStatus !== "" && apiStatus !== "ok" && apiStatus !== "degraded") {
            badge = { label: "Degraded", cls: "degraded" };
        } else { badge = { label: "OK", cls: "ok" }; }

        var lines = [];
        lines.push({ key: "inverter", cls: inverter === "fresh" ? "ok" : (inverter === "stale" ? "degraded" : "error"),
            text: "Inverter telemetry: " + (inverter === "fresh" ? "current (DESS receipt)"
                : inverter === "stale" ? "stale \u2014 last DESS receipt is old"
                : "unavailable \u2014 no current DESS data") });
        lines.push({ key: "devices", cls: (offline + unknown) === 0 ? "ok" : "degraded",
            text: "Device communication: " + (devices.total === 0 ? "no devices configured"
                : (offline + unknown) === 0 ? "all " + devices.total + " devices reporting"
                : devices.reporting + " of " + devices.total + " reporting"
                    + (offline ? ", " + offline + " offline" : "") + (unknown ? ", " + unknown + " unknown" : "")) });
        var pipelineText = {
            "ready": "attached",
            "not-attached": "not attached \u2014 monitoring only, no automatic control decisions on this page",
            "review": "operator review required",
            "blocked": "BLOCKED"
        }[pipeline];
        lines.push({ key: "pipeline", cls: pipeline === "blocked" ? "error"
                : (pipeline === "review" ? "degraded" : "neutral"),
            text: "Control pipeline: " + pipelineText
                + (pipeline !== "ready" && pipelineReasons.length ? " (" + pipelineReasons.join(", ") + ")" : "") });

        return { inverter: inverter, devices: devices, pipeline: pipeline, badge: badge, lines: lines,
            rawCodes: codes.concat(Array.isArray(data && data.warnings) ? data.warnings : []) };
    }

    function renderSystemHealth(data) {
        var health = classifySystemHealth(data);
        if (window.dmNavHealth) window.dmNavHealth.update(data, false);
        if (dom.dashboardWarnings && dom.warningsBody) {
            dom.dashboardWarnings.classList.remove("is-hidden");
            dom.warningsBody.textContent = "";
            for (var i = 0; i < health.lines.length; i++) {
                var line = document.createElement("div");
                line.className = "dm-health-line " + health.lines[i].cls;
                line.dataset.health = health.lines[i].key;
                line.textContent = health.lines[i].text;
                dom.warningsBody.appendChild(line);
            }
            dom.warningsBody.title = health.rawCodes.length ? "Diagnostic codes: " + health.rawCodes.join(", ") : "";
        }
        return health;
    }

    /* -----------------------------------------------------------------------
     * Sensors panel
     * -----------------------------------------------------------------------
     */

    function isFiniteSensorValue(value) {
        return typeof value === "number" && Number.isFinite(value);
    }

    /* Shared rule for the summary card and the Sensors panel: the best-ranked
     * water-temperature reading (fresh valid > valid > cached > stale; list
     * order breaks ties). With no usable reading, the first water-temperature
     * sensor is selected so its unavailable/invalid state is shown, not hidden. */
    function waterTemperatureRank(sensor) {
        if (!isFiniteSensorValue(sensor.value)) { return -1; }
        if (sensor.status === "valid" && sensor.freshness === "fresh") { return 0; }
        if (sensor.status === "valid") { return 1; }
        if (sensor.status === "cached") { return 2; }
        if (sensor.status === "stale") { return 3; }
        return -1;
    }

    function selectWaterTemperatureSensor(sensors) {
        if (!Array.isArray(sensors)) { return null; }
        var firstWaterTemperature = null;
        var best = null;
        var bestRank = Infinity;
        for (var i = 0; i < sensors.length; i++) {
            var sensor = sensors[i];
            if (!sensor || typeof sensor !== "object" || sensor.metric !== "water_temperature") {
                continue;
            }
            if (firstWaterTemperature === null) { firstWaterTemperature = sensor; }
            var rank = waterTemperatureRank(sensor);
            if (rank >= 0 && rank < bestRank) { best = sensor; bestRank = rank; }
        }
        return best || firstWaterTemperature;
    }

    function formatSensorReading(sensor) {
        var status = sensor && typeof sensor === "object" ? sensor.status : "";
        var freshness = sensor && typeof sensor === "object" ? sensor.freshness : "";
        var value = sensor && typeof sensor === "object" ? sensor.value : null;
        var unit = sensor && typeof sensor === "object" ? (sensor.unit || "celsius") : "celsius";
        var isNumeric = isFiniteSensorValue(value);
        var valueText = "\u2014";
        var unitText = "";
        var statusLabel = "unavailable";
        var cssClass = "neutral";

        if (status === "unverified") {
            statusLabel = "Unverified";
            cssClass = "degraded";
        } else if (status === "invalid") {
            statusLabel = "Check reading";
            cssClass = "error";
        } else if (status === "cached") {
            statusLabel = "cached";
            cssClass = "degraded";
        } else if (status === "stale" || freshness === "stale") {
            statusLabel = "stale";
            cssClass = "stale";
        } else if (status === "valid" && freshness === "fresh") {
            statusLabel = "fresh";
            cssClass = "ok";
        } else if (status === "valid") {
            statusLabel = "unavailable";
        }

        if (isNumeric && status !== "unverified" && status !== "invalid" && status !== "unavailable") {
            if (unit === "celsius") {
                valueText = Number(value).toFixed(1);
                unitText = "\u00B0C";
            } else if (unit === "kwh") {
                valueText = Math.round(Number(value)).toString();
                unitText = "kWh";
            } else {
                valueText = String(value);
                unitText = unit;
            }
        }

        return {
            valueText: valueText,
            unitText: unitText,
            statusLabel: statusLabel,
            cssClass: cssClass
        };
    }

    function renderSensorsPanel(snapshot) {
        if (!dom.sensorsPanel) { return; }
        var sensors = snapshot.sensors;
        dom.sensorsPanel.textContent = "";

        if (!Array.isArray(sensors) || sensors.length === 0) {
            var emptyDiv = document.createElement("div");
            emptyDiv.className = "dm-sensor";
            var emptyBody = document.createElement("div");
            emptyBody.className = "dm-sensor-body";
            var emptyDesc = document.createElement("div");
            emptyDesc.className = "dm-sensor-desc";
            emptyDesc.style.textAlign = 'center'; emptyDesc.style.padding = '1rem';
            emptyDesc.textContent = "No sensors available";
            emptyBody.appendChild(emptyDesc);
            emptyDiv.appendChild(emptyBody);
            dom.sensorsPanel.appendChild(emptyDiv);
            /* Also update watertemp mini stat */
            if (dom.miniWatertemp) {
                dom.miniWatertemp.textContent = "\u2014";
                dom.miniWatertemp.className = "dm-stat-mini-val neutral";
            }
            return;
        }

        var selectedWaterTemperature = selectWaterTemperatureSensor(sensors);
        for (var i = 0; i < sensors.length; i++) {
            var sensor = sensors[i];
            if (!sensor || typeof sensor !== "object") { continue; }

            var displayName = safeText(sensor.display_name);
            var rawDescription = sensor.description || "";
            var formatted = formatSensorReading(sensor);

            var sensorDiv = document.createElement("div");
            sensorDiv.className = "dm-sensor";
            var isSummarySource = sensor === selectedWaterTemperature;
            if (isSummarySource) { sensorDiv.dataset.summarySource = "water-temperature"; }

            /* Icon */
            var iconDiv = document.createElement("div");
            iconDiv.className = "dm-sensor-icon";
            iconDiv.className = "dm-sensor-icon";
            var sMetric = sensor.metric || "";
            iconDiv.textContent = sMetric === "energy" ? "\u26A1" : "\uD83C\uDF21";
            sensorDiv.appendChild(iconDiv);

            /* Body */
            var bodyDiv = document.createElement("div");
            bodyDiv.className = "dm-sensor-body";

            var nameDiv = document.createElement("div");
            nameDiv.className = "dm-sensor-name";
            nameDiv.textContent = rawDescription || displayName;
            bodyDiv.appendChild(nameDiv);

            var descDiv = document.createElement("div");
            descDiv.className = "dm-sensor-desc";
            descDiv.textContent = displayName;
            bodyDiv.appendChild(descDiv);

            /* Freshness/status row */
            var metaDiv = document.createElement("div");
            metaDiv.style.marginTop = '0.3rem'; metaDiv.style.display = 'flex'; metaDiv.style.gap = '0.4rem'; metaDiv.style.alignItems = 'center';
            var statusSpan = document.createElement("span");
            statusSpan.className = "dm-freshness " + formatted.cssClass;
            statusSpan.textContent = formatted.statusLabel;
            metaDiv.appendChild(statusSpan);
            if (isSummarySource) {
                var summaryTag = document.createElement("span");
                summaryTag.className = "dm-freshness neutral";
                summaryTag.textContent = "summary";
                summaryTag.title = "This reading is shown on the Water Temp summary card";
                metaDiv.appendChild(summaryTag);
            }
            bodyDiv.appendChild(metaDiv);
            sensorDiv.appendChild(bodyDiv);

            /* Value */
            var valDiv = document.createElement("div");
            valDiv.className = "dm-sensor-val " + formatted.cssClass;
            valDiv.textContent = formatted.valueText;
            if (formatted.unitText) {
                var unitSpan = document.createElement("span");
                unitSpan.className = "dm-sensor-unit";
                unitSpan.textContent = formatted.unitText;
                valDiv.appendChild(unitSpan);
            }
            sensorDiv.appendChild(valDiv);

            dom.sensorsPanel.appendChild(sensorDiv);
        }

        if (dom.miniWatertemp) {
            var miniFormatted = formatSensorReading(selectedWaterTemperature);
            dom.miniWatertemp.textContent = miniFormatted.valueText + miniFormatted.unitText;
            dom.miniWatertemp.className = "dm-stat-mini-val " + miniFormatted.cssClass;
        }
    }

    /* -----------------------------------------------------------------------
     * Startup reset badge
     * -----------------------------------------------------------------------
     */

    function renderStartupReset(snapshot) {
        if (!snapshot) { return; }
        var startupResetStatus = snapshot.startup_reset_status;
        if (!startupResetStatus || !dom.startupResetBadge) { return; }
        dom.startupResetBadge.classList.remove("is-hidden");
        var badgeClass = "dm-badge";
        var label = "Startup Reset: " + startupResetStatus;
        if (startupResetStatus === "in_progress") {
            badgeClass += " degraded";
        } else if (startupResetStatus === "confirmed") {
            badgeClass += " ok";
        } else if (startupResetStatus === "blocked") {
            badgeClass += " error";
        }
        dom.startupResetBadge.className = badgeClass;
        dom.startupResetBadge.textContent = label;
    }

    /* -----------------------------------------------------------------------
     * Winter intelligence diagnostic (read-only; textContent only, no controls)
     * -----------------------------------------------------------------------
     */

    var WINTER_DECISION_CLASSES = {
        RECOVERY_OR_FAULT_HOLD: "dm-badge error",
        WINTER_GRID_HOLD: "dm-badge degraded",
        EVENING_RESERVE_CONSERVATION: "dm-badge degraded",
        SOLAR_CHARGING_OBSERVATION: "dm-badge muted",
        SOLAR_RETURN_CANDIDATE: "dm-badge muted"
    };
    var WINTER_FRESHNESS_LABELS = {
        RECEIPT_CURRENT_MEASUREMENT_UNVERIFIED: "receipt current \u00b7 measurement unverified",
        RECEIPT_STALE: "receipt stale",
        RECEIPT_IN_FUTURE: "receipt time invalid",
        UNAVAILABLE: "unavailable"
    };
    var WINTER_DERIVED_FIELDS = ["winterSolar", "winterCharging", "winterReserve", "winterInterlock", "winterCoordination",
        "winterCoordinationProfile", "winterOutputPriority", "winterChargerState", "winterChargePolicy",
        "winterCoordinationHistory", "winterCoordinationLockout", "winterReceipt"];

    function setWinterText(el, value) {
        if (el) { el.textContent = safeText(value); }
    }

    function setWinterList(listEl, items) {
        if (!listEl) { return; }
        while (listEl.firstChild) { listEl.removeChild(listEl.firstChild); }
        var values = Array.isArray(items) && items.length > 0 ? items : ["\u2014"];
        for (var i = 0; i < values.length && i < 40; i++) {
            var li = document.createElement("li");
            li.textContent = safeText(values[i]);
            listEl.appendChild(li);
        }
    }

    function formatWinterTelemetry(t) {
        if (!t || typeof t !== "object") { return "unavailable"; }
        var parts = [
            "responses " + safeText(t.responses),
            "repeats " + safeText(t.repeated_responses),
            "changed " + safeText(t.changed_payloads),
            "transitions " + safeText(t.mode_transitions_observed),
            "checkpoints " + safeText(t.checkpoints),
            "verified " + safeText(t.verified_independent_observations),
            "drops " + safeText(t.queue_drops),
            "checkpoint " + safeText(t.checkpoint_interval_seconds) + "s (" + safeText(t.checkpoint_context) + ")"
        ];
        return parts.join(" \u00b7 ");
    }

    function renderWinterCoordination(c, current) {
        c = c && typeof c === "object" ? c : null;
        var suffix = current ? "" : " \u00b7 not current";
        if (!c) {
            [dom.winterCoordination, dom.winterCoordinationProfile, dom.winterOutputPriority, dom.winterChargerState,
             dom.winterChargePolicy, dom.winterCoordinationHistory, dom.winterCoordinationLockout,
             dom.winterLoopPhase, dom.winterLoopDesired, dom.winterLoopReadback, dom.winterLoopReason,
             dom.winterLoopLockout, dom.winterLoopCommand].forEach(function (el) {
                setWinterText(el, "unavailable");
            });
            setWinterList(dom.winterCoordinationReasons, []);
            return;
        }
        setWinterText(dom.winterCoordination, safeText(c.state) + suffix);
        setWinterText(dom.winterCoordinationProfile, safeText(c.desired_profile) + suffix);
        setWinterText(dom.winterOutputPriority, safeText(c.reported_output_priority) + " / "
            + safeText(c.output_priority_quality) + suffix);
        setWinterText(dom.winterChargerState, safeText(c.charger_state) + " / "
            + safeText(c.charger_provenance) + suffix);
        setWinterText(dom.winterChargePolicy, safeText(c.charge_policy_state) + " / "
            + safeText(c.charge_policy_provenance) + " / verified "
            + safeText(c.charge_policy_verified) + suffix);
        setWinterText(dom.winterCoordinationHistory, "cycles " + safeText(c.recovery_cycles)
            + " · mode changes " + safeText(c.mode_changes)
            + " · continuity " + (c.continuity_uncertain ? "uncertain" : "observed")
            + (c.conflict ? " · conflict" : "") + suffix);
        setWinterText(dom.winterCoordinationLockout,
            (c.lockout_expires_at ? formatLondonTimestamp(c.lockout_expires_at) : "none") + suffix);
        setWinterList(dom.winterCoordinationReasons, c.reasons);
        renderCoordinationLoop(c, suffix);
    }

    function renderCoordinationLoop(c, suffix) {
        if (!c.loop_phase) {
            [dom.winterLoopPhase, dom.winterLoopDesired, dom.winterLoopReadback, dom.winterLoopReason,
             dom.winterLoopLockout, dom.winterLoopCommand].forEach(function (el) { setWinterText(el, "not attached"); });
            return;
        }
        setWinterText(dom.winterLoopPhase, safeText(c.loop_phase) + " · SBU trial " + safeText(c.loop_sbu_trial_authorization)
            + " · protective " + safeText(c.loop_protective_authorization) + " · limits " + safeText(c.loop_limits_source) + suffix);
        setWinterText(dom.winterLoopDesired, safeText(c.loop_desired_output_priority) + " / "
            + safeText(c.loop_desired_charger_mode) + suffix);
        // Readbacks are shown exactly as read; a setting is not physical mode.
        setWinterText(dom.winterLoopReadback, safeText(c.loop_output_readback) + " / "
            + safeText(c.loop_charger_readback) + " (setting readback; physical mode not proven)" + suffix);
        setWinterText(dom.winterLoopReason, safeText(c.loop_transition_reason) + " · "
            + (Array.isArray(c.loop_reasons) ? c.loop_reasons.join(", ") : "—") + suffix);
        setWinterText(dom.winterLoopLockout, (c.loop_lockout_active ? "ACTIVE until " : "inactive")
            + (c.loop_lockout_until ? (c.loop_lockout_active ? "" : " · last ") + formatLondonTimestamp(c.loop_lockout_until) : "")
            + " · failures " + safeText(c.loop_failure_count) + suffix);
        setWinterText(dom.winterLoopCommand, c.loop_command_status
            ? safeText(c.loop_command_status) + " · " + safeText(c.loop_command_reason) + " · readback "
              + safeText(c.loop_command_reported_priority) + suffix
            : "none this cycle" + suffix);
    }

    function renderWinterDiagnostics(snapshot) {
        if (!dom.winterPanel) { return; }
        var w = snapshot ? snapshot.winter_diagnostics : null;
        if (!w || typeof w !== "object") {
            setWinterText(dom.winterDecision, "UNAVAILABLE");
            if (dom.winterDecision) { dom.winterDecision.className = "dm-badge"; }
            setWinterText(dom.winterFreshness, "unavailable");
            if (dom.winterFreshness) { dom.winterFreshness.className = "dm-badge"; }
            [dom.winterSolar, dom.winterCharging, dom.winterReserve, dom.winterInterlock, dom.winterCoordination,
             dom.winterCoordinationProfile, dom.winterOutputPriority, dom.winterChargerState, dom.winterChargePolicy,
             dom.winterCoordinationHistory, dom.winterCoordinationLockout,
             dom.winterLoopPhase, dom.winterLoopDesired, dom.winterLoopReadback, dom.winterLoopReason,
             dom.winterLoopLockout, dom.winterLoopCommand,
             dom.winterReceipt,
             dom.winterMeasurement, dom.winterPersistence, dom.winterLastEval, dom.winterFailure,
             dom.winterTelemetry].forEach(function (el) { setWinterText(el, "unavailable"); });
            setWinterList(dom.winterReasons, ["WINTER_DIAGNOSTICS_UNAVAILABLE"]);
            setWinterList(dom.winterMissing, []);
            return;
        }
        /* The runtime path cannot produce battery-use eligibility; never style anything as "ok". */
        var evaluated = w.status === "ok";
        if (!evaluated) {
            /* No current evaluated data: never show earlier decision/charging values or receipt freshness. */
            var label = w.status === "evaluation_failed" ? "unavailable (evaluation failed)" : "unavailable";
            setWinterText(dom.winterDecision, "UNAVAILABLE");
            if (dom.winterDecision) { dom.winterDecision.className = "dm-badge degraded"; }
            setWinterText(dom.winterFreshness, w.status === "evaluation_failed" ? "evaluation failed" : "unavailable");
            if (dom.winterFreshness) { dom.winterFreshness.className = "dm-badge degraded"; }
            WINTER_DERIVED_FIELDS.forEach(function (key) { setWinterText(dom[key], label); });
            setWinterList(dom.winterCoordinationReasons, []);
        } else {
            var current = w.freshness === "RECEIPT_CURRENT_MEASUREMENT_UNVERIFIED";
            var asOf = current ? "" : " \u00b7 as of " + (WINTER_FRESHNESS_LABELS[w.freshness] || "unavailable receipt") + ", not current";
            setWinterText(dom.winterDecision, w.decision);
            if (dom.winterDecision) { dom.winterDecision.className = WINTER_DECISION_CLASSES[w.decision] || "dm-badge"; }
            setWinterText(dom.winterFreshness, WINTER_FRESHNESS_LABELS[w.freshness] || "unavailable");
            if (dom.winterFreshness) { dom.winterFreshness.className = current ? "dm-badge muted" : "dm-badge degraded"; }
            setWinterText(dom.winterSolar, safeText(w.solar_opportunity) + asOf);
            var charging = safeText(w.charging_context);
            if (w.charger_priority_reported) { charging += " \u00b7 charger " + safeText(w.charger_priority_reported); }
            if (w.charge_current_a_reported !== null && w.charge_current_a_reported !== undefined) {
                charging += " \u00b7 " + safeText(w.charge_current_a_reported) + " A reported";
            }
            setWinterText(dom.winterCharging, charging + asOf);
            setWinterText(dom.winterReserve, w.reserve_evidence_quality);
            setWinterText(dom.winterInterlock, safeText(w.interlock_decision) + " / " + safeText(w.interlock_state)
                + (w.post_recovery_deadlock ? " \u00b7 post-recovery deadlock" : "") + asOf);
            var receipt = w.received_at ? formatLondonTimestamp(w.received_at) : "unavailable";
            if (w.receipt_age_seconds !== null && w.receipt_age_seconds !== undefined) {
                receipt += " (" + Math.round(Number(w.receipt_age_seconds)) + " s ago)";
            }
            setWinterText(dom.winterReceipt, receipt);
            renderWinterCoordination(w.coordination, current);
        }
        setWinterText(dom.winterMeasurement, w.measurement_time ? w.measurement_time : "unverified (" + safeText(w.timestamp_quality) + ")");
        setWinterText(dom.winterPersistence, w.persistence_status);
        var lastEval = w.last_successful_evaluation ? formatLondonTimestamp(w.last_successful_evaluation) : "none";
        if (!evaluated && w.last_successful_evaluation) { lastEval += " (last successful; latest evaluation failed)"; }
        setWinterText(dom.winterLastEval, lastEval);
        var failure = "none";
        if (w.diagnostic_failure) {
            failure = safeText(w.diagnostic_failure) + " \u00b7 " + safeText(w.failure_count) + " total";
            var h = w.historical_last_success;
            if (h && typeof h === "object" && h.last_successful_evaluation) {
                failure += " \u00b7 last successful result " + safeText(h.decision) + " at "
                    + formatLondonTimestamp(h.last_successful_evaluation) + " (historical, not current)";
            }
        }
        setWinterText(dom.winterFailure, failure);
        setWinterText(dom.winterTelemetry, formatWinterTelemetry(w.telemetry));
        setWinterList(dom.winterReasons, w.reasons);
        setWinterList(dom.winterMissing, w.missing_requirements);
    }

    /* -----------------------------------------------------------------------
     * Rendering
     * -----------------------------------------------------------------------
     */

    function renderUnavailable() {
        if (window.dmNavHealth) window.dmNavHealth.update(null, false);
        if (dom.dashboardUnavailable) dom.dashboardUnavailable.classList.remove("is-hidden");
        if (dom.dashboardContent) dom.dashboardContent.classList.add("is-hidden");
    }

    function renderSnapshot(data) {
        if (!data || typeof data !== "object") { renderUnavailable(); return; }
        var snapshot = data.snapshot;
        if (snapshot === null || snapshot === undefined) { renderUnavailable(); return; }

        if (dom.dashboardUnavailable) dom.dashboardUnavailable.classList.add("is-hidden");
        if (dom.dashboardContent) dom.dashboardContent.classList.remove("is-hidden");

        /* Alert strip */
        renderAlertStrip(data);

        /* Source indicator and operator summary */
        renderSourceIndicator(snapshot);
        renderInverterFreshness(snapshot);
        renderInverterOperatingStatus(snapshot);
        renderOperatorSummary(snapshot);

        /* Startup reset */
        renderStartupReset(snapshot);

        /* System health: inverter telemetry, device communication and control
           pipeline are shown separately with operator labels (raw codes in tooltip). */
        renderSystemHealth(data);

        /* Loads table */
        renderLoadsTable(snapshot);

        /* Sensors panel */
        renderSensorsPanel(snapshot);

        /* Winter intelligence diagnostic (read-only) */
        renderWinterDiagnostics(snapshot);

        /* Hidden compatibility */
        if (dom.summaryStatus && data.status) dom.summaryStatus.textContent = safeText(data.status);
        if (dom.summaryApiStatus) dom.summaryApiStatus.textContent = "API: " + safeText(data.status);
        if (dom.snapshotTimestamp) dom.snapshotTimestamp.textContent = "Snapshot: " + formatTimestamp(snapshot.created_at);

        /* Footer updated time */
        if (dom.footerUpdated) {
            dom.footerUpdated.textContent = "just now";
        }
    }

    /* -----------------------------------------------------------------------
     * Polling engine
     * -----------------------------------------------------------------------
     */

    function scheduleNextPoll(delayMs) {
        if (pollTimeoutId) { clearTimeout(pollTimeoutId); }
        pollTimeoutId = setTimeout(function () {
            pollTimeoutId = null;
            executePoll();
        }, delayMs);
    }

    function executePoll() {
        if (currentAbortController) { currentAbortController.abort(); }
        currentAbortController = new AbortController();

        var timeoutId = setTimeout(function () {
            currentAbortController.abort();
        }, REQUEST_TIMEOUT_MS);

        fetch("/control/state", {
            method: "GET",
            credentials: "same-origin",
            signal: currentAbortController.signal,
            headers: { "Accept": "application/json" }
        })
            .then(function (response) {
                clearTimeout(timeoutId);
                currentAbortController = null;
                if (response.status === 401) { handleUnauthenticated(); return; }
                if (!response.ok) { handleHttpError(response.status); scheduleNextPoll(computeDelay()); return; }
                return response.json().then(function (data) {
                    handleSuccessfulResponse(data);
                    scheduleNextPoll(computeDelay());
                });
            })
            .catch(function (error) {
                clearTimeout(timeoutId);
                currentAbortController = null;
                handleNetworkError(error);
                scheduleNextPoll(computeDelay());
            });
    }

    function handleSuccessfulResponse(data) {
        consecutiveFailures = 0;
        lastSuccessfulResponseTime = Date.now();
        lastSnapshot = data;
        clearStaleTimers();
        /* The connection itself succeeded; the nav badge then shows the
           classified system health (renderSystemHealth), not the raw API status. */
        setConnectionState("online");
        renderSnapshot(data);
        updateLastRefresh();
        startStaleTimers();
    }

    function handleHttpError(status) {
        if (window.dmNavHealth) window.dmNavHealth.update(null, true);
        consecutiveFailures++;
        if (status >= 400 && status < 500) {
            if (lastSnapshot && connectionState === "online") { setConnectionState("degraded"); }
        } else if (status >= 500) {
            if (consecutiveFailures >= MAX_CONSECUTIVE_BACKOFF) { setConnectionState("offline"); }
        }
    }

    function handleNetworkError(/* error */) {
        if (window.dmNavHealth) window.dmNavHealth.update(null, true);
        consecutiveFailures++;
        if (consecutiveFailures >= MAX_CONSECUTIVE_BACKOFF) { setConnectionState("offline"); }
    }

    function handleUnauthenticated() {
        if (pollTimeoutId) { clearTimeout(pollTimeoutId); pollTimeoutId = null; }
        if (currentAbortController) { currentAbortController.abort(); currentAbortController = null; }
        clearStaleTimers();
        consecutiveFailures = 0;
        window.location.href = "/login";
    }

    function updateLastRefresh() {
        if (lastSuccessfulResponseTime && dom.lastRefresh) {
            var seconds = Math.floor((Date.now() - lastSuccessfulResponseTime) / 1000);
            dom.lastRefresh.textContent = "Last updated: " + seconds + "s ago";
        }
    }

    /* -----------------------------------------------------------------------
     * Visibility handling
     * -----------------------------------------------------------------------
     */

    function onVisibilityChange() {
        if (document.hidden) {
            if (pollTimeoutId) { clearTimeout(pollTimeoutId); pollTimeoutId = null; }
            if (!currentAbortController) { scheduleNextPoll(POLL_HIDDEN_MS); }
        } else {
            if (pollTimeoutId) { clearTimeout(pollTimeoutId); pollTimeoutId = null; }
            executePoll();
        }
    }

    /* -----------------------------------------------------------------------
     * Unload handling
     * -----------------------------------------------------------------------
     */

    function onBeforeUnload() {
        if (pollTimeoutId) { clearTimeout(pollTimeoutId); pollTimeoutId = null; }
        if (currentAbortController) { currentAbortController.abort(); currentAbortController = null; }
        if (refreshTickId) { clearTimeout(refreshTickId); refreshTickId = null; }
        clearStaleTimers();
    }

    /* -----------------------------------------------------------------------
     * Footer ticker
     * -----------------------------------------------------------------------
     */

    var refreshTickId = null;

    function scheduleRefreshTick() {
        if (refreshTickId) { clearTimeout(refreshTickId); }
        refreshTickId = setTimeout(function () {
            if (lastSuccessfulResponseTime && dom.footerUpdated) {
                var seconds = Math.floor((Date.now() - lastSuccessfulResponseTime) / 1000);
                dom.footerUpdated.textContent = seconds + "s ago";
            }
            scheduleRefreshTick();
        }, 1000);
    }

    /* -----------------------------------------------------------------------
     * Startup
     * -----------------------------------------------------------------------
     */

    function start() {
        cacheDom();
        /* Skip polling on analytics page */
        if (dom.isAnalyticsPage) { return; }
        document.addEventListener("visibilitychange", onVisibilityChange);
        window.addEventListener("beforeunload", onBeforeUnload);
        window.addEventListener("pagehide", onBeforeUnload);
        executePoll();
        scheduleRefreshTick();
    }

    /* The Controls page hosts the winter diagnostic panel; reuse this renderer there. */
    if (typeof window !== "undefined") {
        window.dessmonitorWinterDiagnostics = { render: renderWinterDiagnostics };
        /* Pure display rules, exposed for the JS unit tests. */
        window.dessmonitorDashboardModel = {
            effectiveLoadState: effectiveLoadState,
            selectWaterTemperatureSensor: selectWaterTemperatureSensor,
            formatSensorReading: formatSensorReading,
            classifySystemHealth: classifySystemHealth
        };
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", start);
    } else {
        start();
    }
})();
