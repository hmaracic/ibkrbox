from datetime import date, datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest
from click.testing import CliRunner
from ib_async import ContractDetails

from ibkrbox import cli as cli_module
from ibkrbox import ibkrbox as box

TODAY = date(2026, 11, 17)
OPEN = datetime(2026, 11, 17, 15, 0, tzinfo=timezone.utc)  # 10:00 in New York
HOURS = "20261117:0930-20261117:1615;20261118:0930-20261118:1615;20261121:CLOSED"


class FakeTrade:
    def __init__(self, contract, order):
        self.contract, self.order = contract, order
        self.orderStatus = NS(status="Submitted", filled=D(0), avgFillPrice=None)

    def filled(self):
        return self.orderStatus.filled

    def isDone(self):
        return self.orderStatus.status in ("Filled", "Cancelled", "Inactive")

    def isUncertain(self):
        return self.orderStatus.status == "Disconnected"


# As IBKR does it: options are listed under their last trading day, and only the
# symbol has the expiry, usually the day after.
LISTED = {
    "20261116": "261117",
    "20261217": "261218",
    "20270114": "270115",
    "20270218": "270219",
    "20270318": "270319",
    "20270616": "270617",
    "20271216": "271217",
    "20300619": "300621",  # two days, with a holiday in between
}


class FakeIB:
    """Keeps at most what TWS would: orders by id, each with its price history."""

    def __init__(self, fill_at=None, fills=None, confirm_cancel=True, unknown=()):
        self.fill_at, self.fills = fill_at, fills
        self.confirm_cancel, self.unknown = confirm_cancel, unknown
        self.orders, self.prices, self.trade = [], [], None
        self.cancelled = self.disconnected = False
        self.hours, self.slept, self.bag = HOURS, 0, None

    def qualifyContracts(self, *contracts):
        for i, c in enumerate(contracts):
            c.conId = i + 1
        result = []
        for c in contracts:
            listed = c.lastTradeDateOrContractMonth
            known = c.strike not in self.unknown
            if c.secType == "OPT":
                known = known and listed in LISTED
                strike = f"{int(c.strike * 1000):08}"
                c.localSymbol = f"SPX   {LISTED.get(listed)}{c.right}{strike}"
            result.append(c if known else None)
        return result

    def reqSecDefOptParams(self, *_):
        return [
            NS(tradingClass="SPXW", exchange="SMART", expirations=["20270319"]),
            NS(tradingClass="SPX", exchange="SMART", expirations=list(LISTED)),
        ]

    def reqContractDetails(self, _):
        return [ContractDetails(timeZoneId="US/Eastern", liquidHours=self.hours)]

    def placeOrder(self, contract, order):
        self.bag = contract
        if self.trade is None or self.trade.order is not order:
            self.orders.append(order)
            self.trade = FakeTrade(contract, order)
        self.prices.append(order.lmtPrice)
        if self.fill_at is not None and order.lmtPrice >= self.fill_at:
            status = self.trade.orderStatus
            status.filled = D(self.fills or order.totalQuantity)
            status.avgFillPrice = order.lmtPrice
            if status.filled == order.totalQuantity:
                status.status = "Filled"
        return self.trade

    def cancelOrder(self, order):
        self.cancelled = True
        if self.confirm_cancel:
            self.trade.orderStatus.status = "Cancelled"

    def sleep(self, seconds):
        self.slept += seconds

    def disconnect(self):
        self.disconnected = True


@pytest.fixture(autouse=True)
def fixed_day(monkeypatch):
    monkeypatch.setattr(box, "today", lambda: TODAY)
    monkeypatch.setattr(box, "now", lambda: OPEN)

    def offline(*_):
        raise OSError("tests do not use the network")

    monkeypatch.setattr(box, "download", offline)


# Real rows, published by Treasury and Haven on 15 and 16 December 2026.
CSV = """Date,"1 Mo","1.5 Month","2 Mo","3 Mo","4 Mo","6 Mo","1 Yr","2 Yr","3 Yr"
12/15/2026,4.30,4.34,4.39,4.39,4.49,4.58,4.67,4.67,4.66
12/16/2026,4.30,4.34,4.40,4.39,4.50,4.58,4.69,4.71,4.70
"""
HAVEN = """date,tenor_days,rate,confidence
meta,sourceAsOf,2026-12-15,lastCheckedAt,2026-12-16T20:50:02.387Z,freshness,fresh
2026-12-16,30,0.04539713,trade
2026-12-16,90,0.04651551,trade
2026-12-16,180,0.04826209,trade
2026-12-16,365,0.05046797,trade
2026-12-16,730,0.05029467,trade
2026-12-16,1095,0.05009169,trade
2026-12-15,30,0.04548672,trade
2026-12-15,365,0.05034493,trade
"""


def december(monkeypatch, haven=HAVEN, treasury=CSV, day=date(2026, 12, 17)):
    """The day after the sample rates; an Exception stands for a failed download."""

    def serve(content):
        def download(*_):
            if isinstance(content, Exception):
                raise content
            return content

        return download

    monkeypatch.setattr(box, "today", lambda: day)
    monkeypatch.setattr(box, "download_treasury", serve(treasury))
    monkeypatch.setattr(box, "download_haven", serve(haven))


def run(monkeypatch, args, ib=None, answer="y\n"):
    ib = ib or FakeIB()
    monkeypatch.setattr(box, "get_ib", lambda *_: ib)
    return CliRunner().invoke(cli_module.cli, args.split(), input=answer), ib


REAL = "-a 50000 -m 2 --short --s1 6500 --s2 7000 -l -496.15 --offset 0.25 -t 240"


# -- prices ----------------------------------------------------------------


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("offset", [None, 0, 0.05, 0.25, 0.5, 1.0, 2.5])
def test_ladder_never_passes_the_offset(sign, offset):
    for ticks in range(9000, 19900, 7):
        limit = D(sign * ticks) * box.DEFAULT_STEP
        prices = box.price_ladder(limit, offset)
        assert prices[0] == limit
        assert prices[-1] == limit + D(str(offset or 0))
        assert all(b - a == box.DEFAULT_STEP for a, b in zip(prices, prices[1:]))


def test_uneven_offset_and_limit_never_round_to_a_worse_price():
    assert box.price_ladder(-988.32, 0.12) == [D("-988.35"), D("-988.30"), D("-988.25")]
    assert box.price_ladder(988.32) == [D("988.30")]


def test_step():
    def tries(limit, offset, step):
        tick = box.tick_for_step(step)
        return [float(p) for p in box.price_ladder(limit, offset, step, tick)]

    assert tries(-989, 0.2, 0.1) == [-989.00, -988.90, -988.80]
    # the end price is tried although 0.55 is not a multiple of the step
    assert tries(-989, 0.55, 0.25) == [-989.00, -988.75, -988.50, -988.45]
    assert tries(-989, 0.2, 5) == [-989.00, -988.80]
    assert tries(-988.32, 0.03, 0.01) == [-988.32, -988.31, -988.30, -988.29]
    assert tries(-988.32, None, 0.02) == [-988.32]
    assert tries(-988.32, None, 0.05) == [-988.35]


@pytest.mark.parametrize("step", [0.01, 0.02, 0.05, 0.07, 0.25])
@pytest.mark.parametrize("sign", [1, -1])
def test_any_step_goes_from_start_to_end_and_not_past_it(sign, step):
    tick = box.tick_for_step(step)
    for cents in range(90000, 99000, 137):
        for offset in (0.01, 0.1, 0.33, 1.0):
            limit = D(sign * cents) / 100
            prices = box.price_ladder(limit, offset, step, tick)
            assert limit - tick < prices[0] <= limit
            end = prices[0] + D(str(offset))
            assert end - tick < prices[-1] <= end
            gaps = [b - a for a, b in zip(prices, prices[1:])]
            assert all(g == D(str(step)) for g in gaps[:-1])
            assert all(0 < g <= D(str(step)) for g in gaps)
            assert all(p % tick == 0 for p in prices)


def test_bad_steps_are_refused():
    for step, es in ((0, False), (-0.05, False), (0.005, False), (0.01, True)):
        with pytest.raises(box.BoxError):
            box.tick_for_step(step, es)


@pytest.mark.parametrize("limit", [-476.1, 476.1])
@pytest.mark.parametrize("offset", [50, -0.5])
def test_unreasonable_offsets_are_refused(limit, offset):
    with pytest.raises(box.BoxError):
        box.price_ladder(limit, offset)


# -- rates -----------------------------------------------------------------


@pytest.mark.parametrize("days", [28, 59, 91, 182, 365, 731, 1826])
def test_rate_and_price_are_inverse(days):
    price = box.price_from_rate(5.0, 1000, days)
    assert box.rate_from_price(price, 1000, days) == pytest.approx(5.0)


def test_known_rates():
    assert box.rate_from_price(-496.15, 500, 59) == pytest.approx(4.90, abs=0.005)
    assert box.simple_rate_from_price(-496.15, 500, 59) == pytest.approx(4.80, abs=0.005)
    assert box.price_from_rate(5.0, 1000, 365) == pytest.approx(952.381, abs=0.001)


def test_days_are_whole_calendar_days():
    assert box.days_to("20270115") == 59
    with pytest.raises(box.BoxError):
        box.days_to("20261117")
    with pytest.raises(box.BoxError):
        box.days_to("2027-01-15")


@pytest.mark.parametrize("days", [14, 28, 92, 365, 1096])
@pytest.mark.parametrize("width", [100, 500, 1000, 2000])
@pytest.mark.parametrize("sign", [1, -1])
def test_rate_offset_reaches_the_end_rate_but_never_passes_it(sign, width, days):
    for start in (3.0, 4.5, 4.69):
        for points in (0, 0.1, 0.25, 1.0):
            limit = sign * box.price_from_rate(start, width, days)
            offset = box.offset_from_rate(limit, start, points, width, days)
            prices = box.price_ladder(limit, offset)
            box.check_prices(prices, width, days)
            end = start - sign * points
            last = box.rate_from_price(prices[-1], width, days)
            beyond = box.rate_from_price(prices[-1] + box.DEFAULT_STEP, width, days)
            if sign < 0:  # borrowing: rates rise
                assert last <= end + 1e-9 < beyond + 1e-9
            else:
                assert last >= end - 1e-9 > beyond - 1e-9


BOX = "--s1 7000 --s2 8000 -e 20270319 --rate-offset 0.25 "


@pytest.mark.parametrize(
    "args, start, end",
    [
        ("--short -r 4.5", 4.50, 4.75),
        ("-r 4.5", 4.50, 4.25),
        ("--short -l 988.50", 4.70, 4.95),
        # 92 days after 17 December: Treasury 4.39, premium 0.30, box rate 4.83.
        # Automatic: the offset is how far past the market rate to go.
        ("--short --source treasury", 4.39, 4.94),
        ("--source treasury", 4.99, 4.44),
        ("--short", 4.39, 5.08),
        ("", 5.13, 4.58),
    ],
)
def test_rate_offset_works_from_any_starting_point(monkeypatch, args, start, end):
    december(monkeypatch)
    result, _ = run(monkeypatch, BOX + args)
    assert result.exit_code == 0, result.output
    rates = [
        float(line.split("= ")[1].split("%")[0])
        for line in result.output.splitlines()
        if line.startswith(("Start:", "End:"))
    ]
    # one price step is 0.021% here, and prices are rounded by up to one step
    assert rates == pytest.approx([start, end], abs=0.025)
    assert "Steps: " in result.output


def test_step_reaches_the_orders(monkeypatch):
    args = BOX.replace("0.25", "0.02") + "--short -l 985.5 --step 0.01 --execute"
    result, ib = run(monkeypatch, args)
    assert result.exit_code == 0, result.output
    assert [str(p) for p in ib.prices[:3]] == ["-985.50", "-985.49", "-985.48"]
    assert box.rate_from_price(ib.prices[-1], 1000, 122) <= (
        box.rate_from_price(985.5, 1000, 122) + 0.02
    )


def test_fine_step_gets_within_a_cent_of_the_end_rate(monkeypatch):
    args = BOX + "--short -r 4.5 --step 0.01 --execute"
    last = run(monkeypatch, args)[1].prices[-1]
    assert box.rate_from_price(last, 1000, 122) <= 4.75
    assert box.rate_from_price(last + D("0.01"), 1000, 122) > 4.75


@pytest.mark.parametrize("premium, end", [(0.5, 5.09), (0, 4.59), (-0.1, 4.49)])
def test_premium(monkeypatch, premium, end):
    december(monkeypatch)
    args = f"--s1 7000 --s2 8000 -e 20270319 --short --source treasury "
    args += f"--premium {premium}"
    result, _ = run(monkeypatch, args)
    line = next(x for x in result.output.splitlines() if x.startswith("End:"))
    assert float(line.split("= ")[1].split("%")[0]) == pytest.approx(end, abs=0.025)


# -- Treasury --------------------------------------------------------------

def test_treasury_columns_are_read_by_name_and_newest_row_wins():
    day, curve = box.parse_treasury_csv(CSV)
    assert day == date(2026, 12, 16) and len(curve) == 9
    assert box.interpolate(curve, 365) == pytest.approx(4.69)
    assert box.interpolate(curve, 547.5) == pytest.approx(4.70)
    assert box.interpolate(curve, 1) == 4.30
    assert box.interpolate(curve, 9999) == 4.70


def test_treasury_uses_last_month_when_this_one_is_empty(monkeypatch):
    asked = []

    def download(month):
        asked.append(month)
        return CSV if month == "202612" else CSV.splitlines()[0]

    monkeypatch.setattr(box, "today", lambda: date(2027, 1, 1))
    monkeypatch.setattr(box, "download_treasury", download)
    monkeypatch.setattr(box, "MAX_RATE_AGE", 99)
    rate = box.get_treasury_rate(365)
    assert rate.percent == pytest.approx(4.69) and rate.day == date(2026, 12, 16)
    assert asked == ["202701", "202612"]


# -- Haven, and its check against Treasury ---------------------------------


def test_haven_rates_are_converted_to_the_rate_used_everywhere_else():
    day, curve = box.parse_haven_csv(HAVEN)
    assert day == date(2026, 12, 16)
    # what 1000 grows to in 90 days under Haven's own convention
    grown = 1000 * (1 + 0.04651551 / 360) ** 90
    assert box.rate_from_price(1000, grown, 90) == pytest.approx(curve[1][1])
    assert [round(rate, 2) for _, rate in curve] == [4.71, 4.83, 5.01, 5.25, 5.23, 5.21]


AUTO = "--s1 7000 --s2 8000 -e 20270319 --short "


def test_haven_is_used_when_treasury_agrees(monkeypatch):
    december(monkeypatch)
    result, _ = run(monkeypatch, AUTO)
    assert "Haven box rate 4.83% (16 Dec)" in result.output
    assert "= 4.69% (16 Dec)" in result.output
    assert "0.14 points apart: using Haven" in result.output
    assert "Going from 4.39% to 5.03%" in result.output
    assert "Start: -989.25 = 4.38% APR" in result.output
    assert "End:   -987.70 = 5.03% APR" in result.output


@pytest.mark.parametrize(
    "treasury, market, short, worse, expected",
    [
        (4.39, 4.83, True, None, (4.39, 5.03)),  # Treasury is lower than 4.53
        (4.60, 4.83, True, None, (4.53, 5.03)),  # Treasury is close
        (5.00, 4.83, True, None, (4.53, 5.03)),  # Treasury is above the box rate
        (4.39, 4.83, True, 0.4, (4.39, 5.23)),
        (4.39, 4.83, True, 0, (4.39, 4.83)),
        (4.39, 4.83, False, None, (5.13, 4.63)),
        (4.39, 4.83, False, 0.1, (5.13, 4.73)),
    ],
)
def test_automatic_range(treasury, market, short, worse, expected):
    result = box.automatic_range(treasury, market, short, worse)
    assert result == pytest.approx(expected)


def test_widest_gap_the_check_allows_still_works(monkeypatch):
    # Treasury 4.393, Haven 5.289: 0.596 from 4.693, and a range of 1.096 points
    december(monkeypatch, haven=scaled(1.092))
    result, _ = run(monkeypatch, AUTO)
    assert result.exit_code == 0 and "Going from 4.39% to 5.49%" in result.output


def test_an_execution_stops_at_the_end_rate(monkeypatch):
    december(monkeypatch)
    ib = run(monkeypatch, AUTO + "--execute")[1]
    rates = [box.rate_from_price(p, 1000, 92) for p in ib.prices]
    assert rates == sorted(rates) and len(ib.orders) == 1
    # 4.3927 to 5.0329, each within one 0.021 step on the safe side
    assert 4.371 < rates[0] <= 4.3927 and 5.011 < rates[-1] <= 5.0329


def scaled(factor):
    lines = [line.split(",") for line in HAVEN.splitlines()]
    for line in lines[2:]:
        line[2] = str(float(line[2]) * factor)
    return "\n".join(",".join(line) for line in lines)


@pytest.mark.parametrize("factor", [100, 10, 1.2, 0.8, 0.01])
def test_a_wrong_haven_rate_never_sends_an_order(monkeypatch, factor):
    december(monkeypatch, haven=scaled(factor))
    result, ib = run(monkeypatch, AUTO + "--execute")
    if factor in (100, 10):  # impossible rates: not used at all
        assert "not using Haven" in result.output
        assert max(box.rate_from_price(p, 1000, 92) for p in ib.prices) <= 4.893
    else:  # possible, but Treasury disagrees
        assert result.exit_code == 1 and "one may be wrong" in result.output
        assert not ib.prices


@pytest.mark.parametrize(
    "haven, why",
    [
        (OSError("no network"), "no network"),
        ("<html>we moved</html>", "Haven has no rates"),
        ("date,tenor_days,rate\n2026-12-16,90,n/a", "could not read"),
        ("date,tenor,rate\n2026-12-16,90,0.0465", "could not read"),
        (HAVEN.splitlines()[0], "Haven has no rates"),
        (HAVEN.replace("2026-12-1", "2026-12-0"), "from 06 Dec 2026"),
        (HAVEN.replace("2026-12-1", "2027-12-1"), "from 16 Dec 2027"),
        ("date,tenor_days,rate\n2026-12-16,30,0.0454", "no rate for 92 days"),
    ],
)
def test_without_haven_it_says_so_and_uses_treasury(monkeypatch, haven, why):
    december(monkeypatch, haven=haven)
    result, _ = run(monkeypatch, AUTO)
    assert result.exit_code == 0, result.output
    assert "WARNING: not using Haven" in result.output and why in result.output
    assert "Going from 4.39% to 4.89%" in result.output


@pytest.mark.parametrize(
    "treasury", [OSError("down"), CSV.replace("12/1", "11/1"), CSV.splitlines()[0]]
)
def test_haven_is_not_trusted_without_the_check(monkeypatch, treasury):
    december(monkeypatch, treasury=treasury)
    result, ib = run(monkeypatch, AUTO + "--execute")
    assert result.exit_code == 1 and "could not be checked" in result.output
    assert not ib.prices


def test_no_source_at_all(monkeypatch):
    december(monkeypatch, haven=OSError("down"), treasury=OSError("down"))
    result, _ = run(monkeypatch, AUTO)
    assert result.exit_code == 1 and "Use --rate or --limit" in result.output


def test_treasury_only_does_not_ask_haven(monkeypatch):
    december(monkeypatch, haven=AssertionError("asked Haven"))
    result, _ = run(monkeypatch, AUTO + "--source treasury")
    assert result.exit_code == 0 and "Haven" not in result.output


def test_rates_survive_a_long_weekend_but_not_a_week(monkeypatch):
    for day, ok in ((21, True), (22, False)):
        december(monkeypatch, day=date(2026, 12, day))
        assert (run(monkeypatch, AUTO)[0].exit_code == 0) is ok


# -- expiry dates ----------------------------------------------------------


@pytest.mark.parametrize(
    "args, expiry, days",
    [
        ("-e 20271217", "20271217", 365),  # the expiry
        ("-e 20271216", "20271217", 365),  # IBKR's date for the same options
        ("-m 12", "20271217", 365),
        ("-m 3", "20270319", 92),
        ("-e 20270617", "20270617", 182),
        ("-e 20300621", "20300621", 1282),
    ],
)
def test_the_real_expiry_is_used_for_days_and_rates(monkeypatch, args, expiry, days):
    december(monkeypatch)
    result, _ = run(monkeypatch, f"--s1 7000 --s2 8000 --short -r 5 {args}")
    assert result.exit_code == 0, result.output
    assert f"box, {expiry}, {days} days" in result.output
    price = -box.price_from_rate(5, 1000, days)
    assert f"Limit: {box.floor_to_tick(price)} = " in result.output


@pytest.mark.parametrize("expiry", ["20271215", "20271218", "20271224", "20270326"])
def test_a_date_without_monthly_options_is_refused(monkeypatch, expiry):
    december(monkeypatch)
    args = f"--s1 7000 --s2 8000 --short -r 5 -e {expiry} --execute"
    result, ib = run(monkeypatch, args)
    assert result.exit_code == 1 and not ib.prices
    assert f"{expiry}" in result.output and "IBKR" in result.output


@pytest.mark.parametrize(
    "symbols",
    [
        ["", "", "", ""],
        ["SPX   271217C07000000"] * 3 + ["SPX   271224P08000000"],
        ["SPX   271217C07000000"] * 3 + ["ESZ7 P8000"],
    ],
)
def test_unclear_symbols_are_refused(symbols):
    with pytest.raises(box.BoxError):
        box.get_real_expiry([NS(localSymbol=x) for x in symbols])


# -- strikes ---------------------------------------------------------------


@pytest.mark.parametrize(
    "args, strikes, boxes, owed",
    [
        ("-a 100000", "7000/8000", 1, "100,000.00"),
        ("-a 200000", "7000/8000", 2, "200,000.00"),
        ("-a 200000 -q 2", "7000/8000", 4, "400,000.00"),
        ("-a 200000 --pair 6000/8000", "6000/8000", 1, "200,000.00"),
        ("-a 50000", "6700/7200", 1, "50,000.00"),
        ("-a 50000 --pair 6500/7000", "6500/7000", 1, "50,000.00"),
        ("-a 100000 --es", "5900/7900", 1, "100,000.00"),
        ("-a 100000 --s1 6500", "6500/7500", 1, "100,000.00"),
    ],
)
def test_automatic_strikes(monkeypatch, args, strikes, boxes, owed):
    monkeypatch.setattr(box, "get_last", lambda *_: 6929.5)
    args += " -e 20270115 -r 4.8 --short --execute"
    result, ib = run(monkeypatch, args)
    assert result.exit_code == 0, result.output
    assert f"\n{boxes} x " in result.output and f" {strikes} box" in result.output
    assert f"Repay:    {owed}" in result.output
    assert ib.orders[0].totalQuantity == boxes


# -- orders ----------------------------------------------------------------


def test_one_order_is_walked_and_then_cancelled(monkeypatch):
    result, ib = run(monkeypatch, REAL + " --execute")
    assert result.exit_code == 0, result.output
    assert len(ib.orders) == 1
    assert [str(p) for p in ib.prices] == [
        "-496.15", "-496.10", "-496.05", "-496.00", "-495.95", "-495.90",
    ]  # fmt: skip
    assert ib.cancelled and ib.disconnected
    assert "Nothing filled" in result.output


def test_without_offset_only_one_price_is_tried(monkeypatch):
    args = REAL.replace("--offset 0.25", "--execute")
    assert run(monkeypatch, args)[1].prices == [D("-496.15")]


def test_stops_when_filled(monkeypatch):
    result, ib = run(monkeypatch, REAL + " --execute", FakeIB(fill_at=D("-496.05")))
    assert ib.prices[-1] == D("-496.05") and not ib.cancelled
    assert "Filled 1 of 1 at -496.05" in result.output


def test_partial_fill_is_reported(monkeypatch):
    ib = FakeIB(fill_at=D("-496.05"), fills=1)
    result, ib = run(monkeypatch, REAL + " -q 3 --execute", ib)
    assert len(ib.orders) == 1 and ib.orders[0].totalQuantity == 3
    assert ib.cancelled and "Filled 1 of 3" in result.output


def test_unconfirmed_cancel_is_an_error(monkeypatch):
    ib = FakeIB(confirm_cancel=False)
    result, ib = run(monkeypatch, REAL + " --execute", ib)
    assert result.exit_code == 1 and "MAY STILL BE LIVE" in result.output


def test_ctrl_c_cancels(monkeypatch):
    ib = FakeIB()
    naps = []

    def sleep(_):
        naps.append(1)
        if len(naps) == 1:
            raise KeyboardInterrupt

    ib.sleep = sleep
    run(monkeypatch, REAL + " --execute", ib)
    assert ib.cancelled


def test_legs(monkeypatch):
    for short, actions in ((True, "SELL BUY BUY SELL"), (False, "BUY SELL SELL BUY")):
        bag, legs = box.build_box(FakeIB(), "20270114", 6500, 7000, short)
        assert [leg.action for leg in bag.comboLegs] == actions.split()
        assert [(o.strike, o.right) for _, o in legs] == [
            (6500, "C"), (6500, "P"), (7000, "C"), (7000, "P"),
        ]  # fmt: skip


@pytest.mark.parametrize(
    "short, es, actions, price",
    [
        ("--short ", "", "SELL BUY BUY SELL", "-496.15"),
        ("", "", "BUY SELL SELL BUY", "496.15"),
        ("--short ", "--es ", "SELL BUY BUY SELL", "-496.15"),
        ("", "--es ", "BUY SELL SELL BUY", "496.15"),
    ],
)
def test_the_whole_order_that_reaches_tws(monkeypatch, short, es, actions, price):
    args = "--s1 6500 --s2 7000 -e 20270115 -l 496.15 -q 3 --acc U123 -t 7 --execute "
    ib = FakeIB()
    asked = []
    qualify = ib.qualifyContracts
    ib.qualifyContracts = lambda *c: asked.extend(c) or qualify(*c)
    result, ib = run(monkeypatch, args + short + es, ib)
    assert result.exit_code == 0, result.output

    (order,) = ib.orders
    # A box is always bought; its sign and legs make it a loan or a deposit.
    assert (order.action, order.orderType, order.tif) == ("BUY", "LMT", "DAY")
    assert str(order.lmtPrice) == price
    assert (order.totalQuantity, order.account) == (3, "U123")
    assert ib.slept == 7 + 1  # 7s at the price, 1s after the cancel

    asked = [o for o in asked if o.secType != "IND"]
    names = ("ES", "EW", "CME", "FOP") if es else ("SPX", "SPX", "SMART", "OPT")
    assert {(o.symbol, o.tradingClass, o.exchange, o.secType) for o in asked} == {names}
    listed = "20270115" if es else "20270114"
    assert {o.lastTradeDateOrContractMonth for o in asked} == {listed}
    assert (ib.bag.symbol, ib.bag.secType, ib.bag.currency) == (names[0], "BAG", "USD")
    assert [leg.action for leg in ib.bag.comboLegs] == actions.split()
    assert [leg.conId for leg in ib.bag.comboLegs] == [o.conId for o in asked]

    # What the legs pay at expiry, at any index level, is what was promised.
    multiplier = 50 if es else 100
    for index in range(0, 20001, 250):
        pays = 0
        for leg, o in zip(ib.bag.comboLegs, asked):
            value = max(0, index - o.strike if o.right == "C" else o.strike - index)
            pays += value if leg.action == "BUY" else -value
        assert pays * multiplier * 3 == (-1 if short else 1) * 500 * multiplier * 3
    cash, owed = 496.15 * multiplier * 3, 500 * multiplier * 3
    verbs = ("Borrow:  ", "Repay:   ") if short else ("Lend:    ", "Receive: ")
    assert f"{verbs[0]} {cash:,.2f}\n{verbs[1]} {owed:,.2f} on 15 Jan" in result.output
    assert f"Interest: {owed - cash:,.2f}\n" in result.output


@pytest.mark.parametrize(
    "utc, opens",
    [
        ((2026, 11, 17, 14, 29), "opens"),  # a minute before it opens
        ((2026, 11, 17, 21, 15), "opens"),  # 16:15, just closed
        ((2026, 11, 21, 15, 0), ""),  # Saturday, and no later hours sent
    ],
)
def test_nothing_is_sent_while_the_market_is_closed(monkeypatch, utc, opens):
    monkeypatch.setattr(box, "now", lambda: datetime(*utc, tzinfo=timezone.utc))
    result, ib = run(monkeypatch, REAL + " --execute")
    assert result.exit_code == 1 and "market is closed" in result.output
    assert opens in result.output and not ib.prices


def test_nothing_is_sent_without_trading_hours(monkeypatch):
    ib = FakeIB()
    ib.hours = ""
    result, ib = run(monkeypatch, REAL + " --execute", ib)
    assert result.exit_code == 1 and not ib.prices


# -- confirmation ----------------------------------------------------------


@pytest.mark.parametrize("answer", ["n\n", "\n", "", "no\n"])
def test_anything_but_yes_sends_nothing(monkeypatch, answer):
    result, ib = run(monkeypatch, REAL + " --execute", answer=answer)
    assert result.exit_code == 1 and not ib.prices and ib.disconnected
    assert "Send this order to TWS at localhost:7496? [y/N]" in result.output


def test_the_summary_comes_before_the_question(monkeypatch):
    output = run(monkeypatch, REAL + " --execute")[0].output
    question = output.index("Send this order")
    for part in ("Start:", "End:", "Market rates", "Borrow:", "Interest:"):
        assert output.index(part) < question
    assert question < output.index("limit -496.15")


@pytest.mark.parametrize("flag", ["-y", "--yes"])
def test_yes_skips_the_question(monkeypatch, flag):
    result, ib = run(monkeypatch, f"{REAL} --execute {flag}", answer="")
    assert result.exit_code == 0 and ib.prices
    assert "Send this order" not in result.output


def test_yes_alone_sends_nothing(monkeypatch):
    result, ib = run(monkeypatch, REAL + " -y")
    assert result.exit_code == 0 and not ib.prices
    assert "Nothing was sent" in result.output


def test_no_question_while_the_market_is_closed(monkeypatch):
    closed = datetime(2026, 11, 17, 9, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(box, "now", lambda: closed)
    assert "Send this" not in run(monkeypatch, REAL + " --execute")[0].output


@pytest.mark.parametrize("change", ["closed", "next day"])
def test_a_late_yes_sends_nothing(monkeypatch, change):
    def confirm(*_, **__):
        if change == "closed":
            late = datetime(2026, 11, 17, 22, 0, tzinfo=timezone.utc)
            monkeypatch.setattr(box, "now", lambda: late)
        else:
            monkeypatch.setattr(box, "today", lambda: date(2026, 11, 18))

    monkeypatch.setattr(cli_module.click, "confirm", confirm)
    result, ib = run(monkeypatch, REAL + " --execute")
    assert result.exit_code == 1 and not ib.prices


def test_lost_connection_is_explained(monkeypatch):
    ib = FakeIB()

    def gone(_):
        raise ConnectionError("Not connected")

    ib.reqContractDetails = gone
    result, _ = run(monkeypatch, REAL + " --execute", ib)
    assert result.exit_code == 1 and "lost the connection" in result.output


# -- market rates in the summary -------------------------------------------


@pytest.mark.parametrize("args", ["-l 989", "-r 4.5", "", "-r 4.5 --rate-offset 0.2"])
def test_the_summary_always_shows_both_rates(monkeypatch, args):
    december(monkeypatch)
    output = run(monkeypatch, AUTO + args)[0].output
    assert (
        "Market rates for 92 days:\n"
        "  Treasury    4.39%  (between the 3-month and 4-month rates, 16 Dec)\n"
        "  Haven boxes 4.83%  (between the 3-month and 6-month rates, 16 Dec)\n"
    ) in output


def test_missing_market_rates_do_not_stop_a_price_you_gave(monkeypatch):
    december(monkeypatch, haven=OSError("down"))
    result, ib = run(monkeypatch, AUTO + "-l 989 --execute")
    assert result.exit_code == 0 and ib.prices
    assert "Haven boxes not available" in result.output


@pytest.mark.parametrize(
    "days, treasury, haven",
    [
        (14, "1-month rate, the shortest", "1-month rate, the shortest"),
        (40, "between the 1-month and 1.5-month", "between the 1-month and 3-month"),
        (90, "between the 2-month and 3-month", "3-month rate"),
        (365, "1-year rate", "1-year rate"),
        (500, "between the 1-year and 2-year", "between the 1-year and 2-year"),
        (730, "2-year rate", "2-year rate"),
        (1100, "3-year rate, the longest", "3-year rate, the longest"),
    ],
)
def test_the_terms_named_are_the_terms_used(days, treasury, haven):
    for parse, text, expected in (
        (box.parse_treasury_csv, CSV, treasury),
        (box.parse_haven_csv, HAVEN, haven),
    ):
        curve = parse(text)[1]
        assert box.describe_basis(curve, days).startswith(expected)


@pytest.mark.parametrize(
    "start, expiry, length",
    [
        ((2026, 12, 17), "20271217", "1 year"),
        ((2026, 12, 17), "20270319", "3 months 2 days"),
        ((2026, 12, 17), "20261218", "1 day"),
        ((2026, 12, 17), "20270117", "1 month"),
        ((2026, 12, 17), "20281215", "1 year 11 months 28 days"),
        ((2026, 12, 18), "20290119", "2 years 1 month 1 day"),
        ((2027, 1, 31), "20270228", "28 days"),
        ((2027, 1, 31), "20270301", "1 month 1 day"),
        ((2028, 2, 29), "20290228", "11 months 30 days"),
    ],
)
def test_length(start, expiry, length):
    assert box.describe_length(expiry, date(*start)) == length


def test_every_price_tried_is_listed_first(monkeypatch):
    args = BOX.replace("0.25", "0.3") + "--short -r 4.5 --step 0.1 --execute"
    result, ib = run(monkeypatch, args)
    before, after = result.output.split("Prices to try, with APR:\n")
    assert f"Steps: {len(ib.prices)} prices, 0.10 apart, 20s each" in before
    words = after.split("Market rates")[0].split()
    listed = list(zip(words[::2], words[1::2]))
    assert listed == [
        (f"{p:.2f}", f"{box.rate_from_price(p, 1000, 122):.2f}%") for p in ib.prices
    ]
    assert len(listed) > 5


def test_one_price_needs_no_list(monkeypatch):
    output = run(monkeypatch, "--s1 7000 --s2 8000 -e 20270319 -l 989")[0].output
    assert "Prices to try" not in output and "Limit:" in output


# -- command line ----------------------------------------------------------


def test_preview_sends_nothing_and_shows_the_rate(monkeypatch):
    result, ib = run(monkeypatch, REAL)
    assert result.exit_code == 0, result.output
    assert not ib.prices
    assert "20270115, 59 days" in result.output
    assert "4.90% APR (4.80% simple)" in result.output
    assert "Start: -496.15 = 4.90% APR" in result.output
    assert "End:   -495.90 = 5.23% APR" in result.output
    assert "Borrow:   49,615.00 (49,590.00 at the end price)\n" in result.output
    assert (
        "Repay:    50,000.00 on 15 Jan 2027, in 1 month 29 days (59 days)\n"
        in result.output
    )
    assert "Interest: 385.00 (410.00 at the end price)\n" in result.output


def test_summary_without_offset_shows_one_price(monkeypatch):
    result, _ = run(monkeypatch, REAL.replace("--offset 0.25", ""))
    assert "Limit: -496.15 = 4.90% APR" in result.output
    assert "Start:" not in result.output and "end price" not in result.output


@pytest.mark.parametrize(
    "args, message",
    [
        ("--s1 6500 --s2 7000 -m 2 -l 496 -r 5", "not both"),
        ("--s1 6500 --s2 7000 -m 2 -a 100000 -l 496", "do not match"),
        ("--s1 7000 --s2 6500 -m 2 -l 496", "lower"),
        ("--s1 6000 --s2 7000 -m 2 -l 496.15 --short", "safety limit"),
        ("--s1 6500 --s2 7000 -m 2 -l 500 --short", "strike width"),
        ("--s1 6500 --s2 7000 -m 2 -l 496.15 --short --offset 5", "safety limit"),
        ("--s1 6500 --s2 7000 -l 496", "--expiry"),
        ("-a 50000 -m 2 -r 5 --offset 1 --rate-offset 0.2", "not both"),
        ("-a 50000 -m 2 -r 5 --rate-offset 25", "0<=x<=1"),
        ("-a 50000 -m 2 -r 5 --premium 0.3", "are for the automatic rate"),
        ("-a 50000 -m 2 --offset 0.5", "Use --rate-offset"),
        ("-a 50000 -m 2 -r 5 --source haven", "are for the automatic rate"),
        ("-a 150000 -m 2 -r 5 --pair 7000/8000", "multiple of 100000"),
        ("-a 100000 -m 2 -r 5 --pair 8000/7000", "must look like"),
        ("-a 100000 -m 2 -r 5 --pair 7000/8000 --es", "needs --amount"),
        ("--s1 7000 --s2 8000 -m 2 -r 5 --pair 7000/8000", "needs --amount"),
        ("-a 50000 -m 2 -l 496 --premium 0.3", "are for the automatic rate"),
        ("-a 50000 -m 2 --premium 30", "-1<=x<=5"),
        ("-a 50000 -m 2 -r 5 --step 0.003", "multiple of 0.01"),
        ("-a 50000 -m 2 -r 5 --step 0.01 --es", "multiple of 0.05"),
        ("-a 50000 -m 2 -r 5 --rate-offset -0.2", "0<=x<=1"),
        ("-a 50500 -m 2", "multiple of 1000"),
    ],
)
def test_mistakes_are_refused_before_any_order(monkeypatch, args, message):
    result, ib = run(monkeypatch, args + " --execute")
    assert result.exit_code != 0 and message in result.output
    assert not ib.prices


def test_unknown_strike_is_named(monkeypatch):
    result, ib = run(monkeypatch, REAL + " --execute", FakeIB(unknown=(6500,)))
    assert "6500C, 6500P" in result.output and not ib.prices


def test_amount_sets_the_width_by_contract_size():
    assert box.width_from_amount(50000) == 500
    assert box.width_from_amount(50000, is_future=True) == 1000


def test_strikes_match_the_amount(monkeypatch):
    monkeypatch.setattr(box, "get_last", lambda *_: 6929.5)
    for amount in range(1000, 300001, 1000):
        s1, s2 = box.get_strikes(FakeIB(), amount)
        assert (s2 - s1) * 100 == amount
