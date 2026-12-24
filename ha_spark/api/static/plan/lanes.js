// This list mirrors plan_view.Action.
export const actions = ["charge", "hold", "export", "skip"];

// Step geometry only. Gaps break paths; horizon slot 0 starts at "now".
export function steps(slots, field, x, slotWidth, y, now) {
    const path = [];
    let previousEnd = null;
    for (const slot of slots) {
        const value = slot[field];
        if (value == null) {
            previousEnd = null;
            continue;
        }
        const at = Date.parse(slot.start);
        const loAt = now ? Math.max(at, Date.parse(now)) : at;
        const lo = now ? Math.max(x(slot.start), x(now)) : x(slot.start);
        const hi = x(slot.start) + slotWidth;
        if (hi <= lo) continue;
        path.push(`${previousEnd === loAt ? "L" : "M"}${lo},${y(value)} L${hi},${y(value)}`);
        previousEnd = at + 30 * 60000;
    }
    return path.join(" ");
}
