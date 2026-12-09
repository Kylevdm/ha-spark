// Invented data only.
export const NOW = "2026-12-09T22:40";
export const SECTIONS = [
  {id: "planning", title: "Planning", gist: "Keep 20 %, charge up to 90 %", fields: [
    {key: "min_soc", label: "Lowest battery level", unit: "%", value: "20", help: "The plan never runs the battery below this."},
    {key: "target_soc_cap", label: "Highest charge target", unit: "%", value: "90", help: "Overnight charging never aims above this."},
    {key: "charge_buffer_pct", label: "Safety margin", unit: "%", value: "10", help: "Extra charge on top of the expected need."},
    {key: "plan_run_time", label: "Evening plan time", unit: "", value: "22:00", type: "time", help: "When the nightly plan is worked out."}]},
  {id: "tariff", title: "Tariff", gist: "Fixed rates, 8p off-peak, 28p peak", fields: [
    {key: "rate_offpeak_gbp_kwh", label: "Off-peak rate", unit: "£/kWh", value: "0.08", help: "Used when no live rate is available."},
    {key: "rate_peak_gbp_kwh", label: "Peak rate", unit: "£/kWh", value: "0.28", help: "Used when no live rate is available."}]},
  {id: "solar", title: "Solar and forecast", gist: "Middle forecast, 14 days of history", fields: [
    {key: "solar_percentile", label: "Solar forecast", unit: "", value: "Middle", options: ["Cautious", "Middle", "Hopeful"], help: "Which forecast estimate the plan uses."}]},
  {id: "household", title: "Household", gist: "24 kWh a day", fields: [
    {key: "expected_load_kwh", label: "Daily use", unit: "kWh", value: "24", help: "Used until enough history is learned."},
    {key: "away_load_factor", label: "Use when away", unit: "× normal", value: "0.4", help: "Applies to Away facts."}]},
  {id: "notifications", title: "Notifications", gist: "Off", fields: [
    {key: "notify_service", label: "Send notices to", unit: "", value: "", help: "A Home Assistant notify service. Empty means off."}]},
  {id: "data", title: "Data sources", gist: "Octopus key set, Axle key not set", fields: [
    {key: "octopus_account_number", label: "Octopus account", unit: "", value: "A-EXAMPLE", help: "From your bill."},
    {key: "octopus_api_key", label: "Octopus API key", secret: true, set: true, help: "Never shown again once saved."},
    {key: "axle_api_key", label: "Axle API key", secret: true, set: false, help: "Only needed for Axle export events."}]},
  {id: "display", title: "Display", gist: "Dates as 16‑01‑2026", fields: [
    {key: "date_format", label: "Date format", unit: "", value: "16-01-2026", options: ["16-01-2026", "16/01/2026", "2026-01-16", "Friday 16 January"], help: "Used on every screen."}]},
];
export const MINE = {key: "min_soc", mine: "25", old: "20", theirs: "30"};
export const FACTS = [
  {id: 4, kind: "low", title: "Low usage", from: "2026-12-09", to: "2026-12-11", effect: "20 % less than normal", note: "", when: "Now"},
  {id: 5, kind: "guests", title: "Guests", from: "2026-12-18", to: "2026-12-22", effect: "30 % more than normal", note: "Spare room in use", when: "In 9 days"},
];
export const NEWFACT = {id: 7, kind: "away", title: "Away", from: "2026-12-27", to: "2026-12-31", effect: "60 % less than normal", note: "", when: "In 18 days", fresh: true};
export const PRESETS = [
  {id: "one_hour", label: "One hour", until: "until about 23:40 today", end: "About 23:40 today", day: "09-12-2026"},
  {id: "until_tomorrow", label: "Until tomorrow", until: "until tomorrow, 10‑12‑2026 at 07:00", end: "07:00 tomorrow", day: "Thursday 10‑12‑2026"},
  {id: "until_resumed", label: "Until I resume", until: "with no end time", end: "When you press Resume", day: "No end time"},
];
export const CLIENTS = [
  {name: "kitchen-display", created: "02-11-2026", used: "today at 22:31"},
  {name: "weekly-report", created: "20-11-2026", used: "never"},
];
// 22 + 1 + 43 characters, the real shape, obviously invented.
export const TOKEN = "EXAMPLE-selector-00000.EXAMPLE-not-a-real-secret-00000000000000000";
