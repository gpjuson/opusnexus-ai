/*
 * OpusNexus AI - shared AI usage-limit alert for the top bar.
 *
 * Polls /api/usage/limits and, when the remaining hourly or weekly allowance of
 * the active AI provider drops to the alert threshold (10%) or below, renders a
 * warning chip inside the given container (placed next to the login name).
 *
 * Usage:
 *   OpusUsageAlert.init('usageLimitAlert', { onClick: () => ... });
 *   OpusUsageAlert.refresh();   // e.g. right after a generation completes
 */
(function (global) {
    const POLL_MS = 5 * 60 * 1000;
    let containerId = null;
    let options = {};
    let timer = null;
    let lastData = null;

    function injectStyles() {
        if (document.getElementById('opusUsageAlertStyles')) return;
        const s = document.createElement('style');
        s.id = 'opusUsageAlertStyles';
        s.textContent = `
            .usage-limit-chip {
                display: inline-flex; align-items: center; gap: 6px;
                padding: 5px 10px; border-radius: 16px; font-size: 12px; font-weight: 600;
                background: #fdecea; color: #b3261e; border: 1px solid #f5c2c0;
                cursor: pointer; white-space: nowrap; animation: usage-chip-pulse 2.4s ease-in-out infinite;
            }
            .usage-limit-chip.exhausted { background: #b3261e; color: #fff; border-color: #b3261e; }
            .usage-limit-chip .material-symbols-outlined { font-size: 16px; }
            @keyframes usage-chip-pulse { 0%,100% { box-shadow: 0 0 0 0 rgba(179,38,30,0.25); } 50% { box-shadow: 0 0 0 4px rgba(179,38,30,0.08); } }
        `;
        document.head.appendChild(s);
    }

    function fmt(n) { return (n || 0).toLocaleString(); }

    function render(data) {
        const el = containerId && document.getElementById(containerId);
        if (!el) return;
        if (!data || !data.alert) {
            el.innerHTML = '';
            el.style.display = 'none';
            return;
        }
        const windows = (data.alert_windows || []).map(w => {
            const d = data[w] || {};
            return `${w === 'hourly' ? 'Hourly' : 'Weekly'}: ${d.remaining_pct}% left (${fmt(d.used)} / ${fmt(d.limit)} tokens)`;
        });
        const minPct = Math.min(...(data.alert_windows || []).map(w => (data[w] || {}).remaining_pct ?? 100));
        const exhausted = minPct <= 0;
        const label = exhausted ? 'AI limit reached' : `AI limit: ${minPct}% left`;
        const tip = `${data.provider_name || 'AI provider'} usage limit warning\n${windows.join('\n')}\n` +
            `Limits are ${data.limit_source === 'admin' ? 'set by your administrator' : "the AI provider's limits"}; usage is shared by all users.`;
        el.style.display = 'inline-flex';
        el.innerHTML = `<span class="usage-limit-chip${exhausted ? ' exhausted' : ''}" role="alert" title="${tip.replace(/"/g, '&quot;')}">
            <span class="material-symbols-outlined">warning</span>${label}</span>`;
        const chip = el.firstElementChild;
        if (chip && typeof options.onClick === 'function') chip.onclick = () => options.onClick(data);
    }

    async function refresh() {
        try {
            const res = await fetch('/api/usage/limits');
            if (!res.ok) return null;
            lastData = await res.json();
            render(lastData);
            if (typeof options.onUpdate === 'function') options.onUpdate(lastData);
            return lastData;
        } catch (e) {
            return null;
        }
    }

    function init(id, opts) {
        containerId = id;
        options = opts || {};
        injectStyles();
        refresh();
        if (timer) clearInterval(timer);
        timer = setInterval(refresh, POLL_MS);
    }

    global.OpusUsageAlert = { init, refresh, get last() { return lastData; } };
})(window);
