/* Shared responsive behavior for the authenticated global navigation. */
(function () {
    'use strict';
    function update(data, error) {
        var badge = document.getElementById('nav-status-badge');
        if (!badge) return;
        var snapshot = data && data.snapshot;
        var warnings = snapshot && Array.isArray(snapshot.warnings) ? snapshot.warnings : [];
        var blocked = warnings.some(function (w) { return w === 'safety-gate-blocked' || w === 'execution-eligibility-blocked'; });
        var review = warnings.indexOf('review-required') >= 0;
        var badStatus = data && data.status && data.status !== 'ok' && data.status !== 'degraded';
        var inverter = snapshot && Array.isArray(snapshot.inverter) && snapshot.inverter[0];
        var stamp = inverter && (inverter.observed_at || inverter.received_at);
        var age = stamp ? Date.now() - Date.parse(stamp) : NaN;
        var stale = !Number.isFinite(age) || age < 0 || age > 420000;
        var loads = snapshot && Array.isArray(snapshot.loads) ? snapshot.loads : [];
        var unavailable = loads.filter(function (d) { return !d || d.available === false || d.online === false || String(d.communication_status || '').toLowerCase() === 'offline' || String(d.freshness || '').toLowerCase() === 'unavailable'; }).length;
        var label = error ? 'API unavailable' : blocked ? 'Safety blocked' : !snapshot ? 'API response unavailable' : stale ? 'Inverter telemetry stale' : unavailable ? 'Device communication degraded' : review ? 'Control review required' : badStatus ? 'API degraded' : 'API OK';
        badge.textContent = label;
        badge.className = 'dm-badge ' + (error || blocked || !snapshot ? 'error' : stale || unavailable || review || badStatus ? 'degraded' : 'ok');
        badge.title = 'API: ' + (error ? 'unavailable' : 'reachable') + '; inverter telemetry: ' + (stale ? 'stale or unavailable' : 'current receipt') + '; device communication: ' + (unavailable ? unavailable + ' unavailable' : 'see device status') + '; control pipeline: ' + (blocked ? 'BLOCKED' : warnings.some(function (w) { return w.indexOf('missing-') === 0; }) ? 'not attached' : 'see control status');
    }
    window.dmNavHealth = { update: update };
    var failures = 0, timer = null, inFlight = false;
    function poll() {
        if (document.hidden || inFlight) return;
        inFlight = true;
        var controller = new AbortController();
        var timeout = setTimeout(function () { controller.abort(); }, 10000);
        fetch('/control/state', {credentials:'same-origin', signal:controller.signal, headers:{Accept:'application/json'}})
            .then(function (response) { if (!response.ok) throw new Error('HTTP ' + response.status); return response.json(); })
            .then(function (data) { failures = 0; update(data, false); })
            .catch(function () { failures++; update(null, true); })
            .finally(function () { inFlight = false; clearTimeout(timeout); timer = setTimeout(poll, Math.min(120000, 15000 * Math.pow(2, Math.min(failures, 3)))); });
    }
    document.addEventListener('visibilitychange', function () { if (!document.hidden && !document.getElementById('dashboard-content')) { clearTimeout(timer); poll(); } });
    document.addEventListener('DOMContentLoaded', function () {
        if (!document.getElementById('dashboard-content')) poll();
        var button = document.getElementById('navHamburger');
        var links = document.getElementById('navLinks');
        if (!button || !links) return;
        button.setAttribute('aria-controls', 'navLinks');
        button.setAttribute('aria-expanded', 'false');
        button.addEventListener('click', function () {
            var open = links.classList.toggle('open');
            button.setAttribute('aria-expanded', open ? 'true' : 'false');
        });
        links.querySelectorAll('a').forEach(function (link) {
            link.addEventListener('click', function () {
                links.classList.remove('open');
                button.setAttribute('aria-expanded', 'false');
            });
        });
    });
}());
