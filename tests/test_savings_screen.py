"""Home savings wording and household dates, exercised under Node."""

import json

from tests.test_home_screen import SCREEN, pytestmark, run_module  # noqa: F401


def test_savings_words():
    script = f"""
        const view = await import({json.dumps(SCREEN.as_uri())});
        const {{savingsRangeWords, coverageWords, axleSentence}} = view;
        console.log(JSON.stringify({{
            period: ["week", "month", "all", "range_canary", "__proto__"].map(savingsRangeWords),
            coverage: [100, 62.51, 0, null].map(coverageWords),
            axle: [0, 2.89, null].map(axle_earnings => axleSentence({{axle_earnings}})),
            words: JSON.stringify(view.SAVINGS_TEXT),
        }}));
    """
    result = run_module(script)
    assert result["period"] == ["This week", "This month", "Since the ledger began",
                                "Another period", "Another period"]
    assert result["coverage"] == ["100% covered", "62.5% covered", "0% covered",
                                  "Coverage unavailable"]
    assert result["axle"] == ["No Axle earnings.", "Including £2.89 estimated Axle earnings.",
                              "Axle earnings unavailable."]
    for banned in ("money saved", "ha-spark savings", "free savings", "extra savings"):
        assert banned not in result["words"].lower()


def test_free_session_sentence_and_ledger_note():
    script = f"""
        process.env.TZ = "Pacific/Honolulu";
        const {{freeSessionLine, ledgerNote}} = await import({json.dumps(SCREEN.as_uri())});
        const codes = ["week", "month", "all"];
        const free = values => freeSessionLine(codes.map((range, i) => ({{
            range, free_session_value: values[i],
        }})));
        console.log(JSON.stringify([
            free([0.72, 2.37, 15.02]), free([0.72, null, 15.02]), free([null, null, null]),
            ledgerNote([{{range: "all", start: "2025-03-14T00:00:00+13:00"}}]),
            ledgerNote([{{range: "all", start: null}}]),
        ]));
    """
    overlap = "Partly counted in Battery savings; never added to them."
    assert run_module(script) == [
        "Free sessions: worth £0.72 this week, £2.37 this month and £15.02 since the ledger began, "
        f"at your normal rate. {overlap}",
        "Free sessions: worth £0.72 this week and £15.02 since the ledger began, "
        f"at your normal rate. This month: value unavailable. {overlap}",
        f"Free sessions: value unavailable. {overlap}",
        "Since the ledger began: from 14 March 2025, when the energy ledger began, "
        "not install day.",
        "Since the ledger began counts from when the energy ledger began, not install day.",
    ]
