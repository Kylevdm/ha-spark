// The recorded SoC: join only neighbouring recorded points, never across a gap.
export function recordedSoc(payload, start, end) {
    if (payload?.sources?.readiness_slots !== "ok") {
        return {status: "unavailable", segments: []};
    }
    const points = new Map();
    for (const row of payload.soc ?? []) {
        const epoch = Date.parse(row.at);
        if (epoch >= start && epoch <= end
            && Number.isFinite(row.planned_pct) && Number.isFinite(row.actual_pct)) {
            points.set(epoch, {...row, epoch});
        }
    }
    const segments = [];
    for (const point of [...points.values()].sort((a, b) => a.epoch - b.epoch)) {
        const last = segments.at(-1);
        if (last && point.epoch - last.at(-1).epoch === 30 * 60 * 1000) last.push(point);
        else segments.push([point]);
    }
    return {status: segments.length ? "ok" : "not recorded", segments};
}

export function todaySoc(payload, failed, timeline) {
    if (!timeline || (!payload && !failed)) return null;
    const start = Date.parse(timeline.today_start);
    if (payload && Date.parse(payload.day?.start) !== start) return null;
    return recordedSoc(payload, start,
        Math.min(Date.parse(timeline.now), Date.parse(timeline.horizon_start) - 1));
}
