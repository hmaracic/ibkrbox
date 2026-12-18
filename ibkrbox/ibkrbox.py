"""Build, price and (optionally) send a box spread to Interactive Brokers.

A box is always sent as a BUY of a four-leg combo:
  * lending  -> positive price (you pay it),
  * borrowing -> negative price (you receive it).
So "a higher signed price" always means "a worse price for you".
"""

import calendar
import csv
import functools
import io
import math
import re
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal
from typing import NamedTuple
from zoneinfo import ZoneInfo

from ib_async import (
    IB,
    ComboLeg,
    Contract,
    Future,
    FuturesOption,
    Index,
    LimitOrder,
    Option,
)

DEFAULT_STEP = Decimal("0.05")
# Cboe accepts SPX boxes in 0.01 steps (its complex book specification). Whether
# CME takes finer ES prices is not verified, so ES stays at multiples of 0.05.
FINE_TICK = Decimal("0.01")
# Seconds to wait for TWS to confirm a cancel.
CANCEL_TIMEOUT = 30
# Safety limits, in percent per year.
MAX_RATE = 15.0
MAX_RATE_SLIPPAGE = 1.0
MAX_OFFSET_FRACTION = Decimal("0.05")
TREASURY_SPREAD = 0.30
# On 80% of days in 2012-2025, 3-month box rates were 0.02 to 0.64 above Treasury,
# and less for longer terms (haven.finance/learn/box-spreads-vs-treasuries). The
# conversion to yearly compounding adds up to 0.2 at today's rates. Around a
# premium of 0.30, this accepts -0.3 to +0.9.
MAX_RATE_DISAGREEMENT = 0.60
# The automatic range around the market rate, in points: how much better than it to
# start, and how much worse to accept. Going further needs --rate-offset.
START_BETTER = 0.30
END_WORSE = 0.20
# Calendar days. Enough for a weekend with a holiday on each side.
MAX_RATE_AGE = 5

# The box market makers quote directly in Cboe's Quoted Spread Book, for the next
# monthly, quarterly and December expiries. Cboe changes it as the index moves.
QUOTED_STRIKES = (7000, 8000)
QUOTED_SINCE = "13 July 2026"
QUOTED_URL = (
    "https://www.cboe.com/us/options/market_statistics/symbol_reference/"
    "quoted_spread_book/"
)

HAVEN_URL = "https://haven.finance/rates/haven-spx-box-rates.csv"

TREASURY_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "daily-treasury-rates.csv/all/{month}?type=daily_treasury_yield_curve"
    "&field_tdr_date_value_month={month}&page&_format=csv"
)


class BoxError(Exception):
    """A problem the user can act on."""


# --------------------------------------------------------------------------
# Dates, rates and prices
# --------------------------------------------------------------------------


def now():
    return datetime.now(timezone.utc)


def today():
    """Today's date where the options trade, not where this computer is."""
    return now().astimezone(ZoneInfo("America/New_York")).date()


def parse_expiry(expiry):
    try:
        return datetime.strptime(expiry, "%Y%m%d").date()
    except ValueError:
        raise BoxError(f"expiry must look like 20270319, got {expiry!r}") from None


def days_to(expiry, start=None):
    """Whole calendar days from the trade date to expiry."""
    days = (parse_expiry(expiry) - (start or today())).days
    if days < 1:
        raise BoxError(f"expiry {expiry} is not in the future")
    return days


def describe_length(expiry, start=None):
    """Time to expiry in calendar terms: '1 year 2 months 3 days'."""
    start, end = start or today(), parse_expiry(expiry)
    months = (end.year - start.year) * 12 + end.month - start.month
    if end.day < start.day:
        months -= 1
    year, month = divmod(start.year * 12 + start.month - 1 + months, 12)
    last_day = calendar.monthrange(year, month + 1)[1]
    days = (end - date(year, month + 1, min(start.day, last_day))).days
    counts = ((months // 12, "year"), (months % 12, "month"), (days, "day"))
    return " ".join(f"{n} {unit}{'s' * (n > 1)}" for n, unit in counts if n)


def price_from_rate(rate, width, days):
    """Box price for an annually compounded rate in percent (EU APR, act/365)."""
    return float(width) / (1 + rate / 100.0) ** (days / 365)


def rate_from_price(price, width, days):
    """Annually compounded rate in percent. The inverse of price_from_rate."""
    return ((float(width) / abs(float(price))) ** (365 / days) - 1) * 100


def simple_rate_from_price(price, width, days):
    """Simple (non-compounded) rate in percent, act/365."""
    return (float(width) / abs(float(price)) - 1) * 365 / days * 100


def tick_for_step(step, is_future=False):
    """The grid prices must be on: 0.05, or 0.01 when the step needs it."""
    step = Decimal(str(step))
    if step > 0 and step % DEFAULT_STEP == 0:
        return DEFAULT_STEP
    if step > 0 and step % FINE_TICK == 0 and not is_future:
        return FINE_TICK
    smallest = DEFAULT_STEP if is_future else FINE_TICK
    raise BoxError(f"--step must be a multiple of {smallest}")


def floor_to_tick(price, tick=DEFAULT_STEP):
    """Round a signed price to a tick, never to one worse than asked for."""
    ticks = (Decimal(str(price)) / tick).to_integral_value(ROUND_FLOOR)
    return ticks * tick


def price_ladder(limit, offset=None, step=DEFAULT_STEP, tick=DEFAULT_STEP):
    """Signed prices to try, from `limit` to at most `limit + offset`.

    The last price is always tried, even if that makes the last step shorter."""
    step = Decimal(str(step))
    start = floor_to_tick(limit, tick)
    offset = Decimal(str(offset or 0))
    if offset < 0:
        raise BoxError("--offset must be positive: it is how far to give way")
    if offset > abs(start) * MAX_OFFSET_FRACTION:
        raise BoxError("--offset must be less than 5% of the limit price")
    end = start + offset // tick * tick
    prices = [start + i * step for i in range(int((end - start) // step) + 1)]
    if prices[-1] < end:
        prices.append(end)
    return prices


def offset_from_rate(
    limit, start_rate, rate_offset, width, days, tick=DEFAULT_STEP
):
    """The price offset that lets the rate get worse by `rate_offset` points.

    Worse is a higher rate when borrowing (negative limit), a lower one when
    lending. The last price is rounded so the rate never passes the end rate."""
    sign = -1 if limit < 0 else 1
    end_rate = start_rate - sign * rate_offset
    end = floor_to_tick(sign * price_from_rate(end_rate, width, days), tick)
    return max(end - floor_to_tick(limit, tick), Decimal(0))


def list_prices(prices, width, days, per_row=5):
    """Every price with its compounded rate, in rows."""
    cells = [f"{p:.2f} {rate_from_price(p, width, days):5.2f}%" for p in prices]
    size = max(len(cell) for cell in cells)
    rows = [cells[i : i + per_row] for i in range(0, len(cells), per_row)]
    return "\n".join("  " + "   ".join(c.rjust(size) for c in row) for row in rows)


def check_prices(
    prices, width, days, tick=DEFAULT_STEP, max_slippage=MAX_RATE_SLIPPAGE
):
    """Refuse prices that are almost certainly a mistake."""
    for price in (prices[0], prices[-1]):
        if not 0 < abs(price) < Decimal(str(width)):
            raise BoxError(
                f"price {abs(price)} must be between 0 and the strike width {width:g}"
            )
    rates = [rate_from_price(p, width, days) for p in (prices[0], prices[-1])]
    if max(rates) > MAX_RATE:
        raise BoxError(
            f"price implies {max(rates):.1f}% a year, above the {MAX_RATE:g}% safety "
            "limit. Check the limit price, strikes and expiry"
        )
    # The start price can be rounded to a rate up to one tick better than asked.
    one_tick = abs(rate_from_price(prices[0] + tick, width, days) - rates[0])
    if abs(rates[1] - rates[0]) > max_slippage + one_tick:
        raise BoxError(
            f"the offset would move the rate from {rates[0]:.2f}% to {rates[1]:.2f}%, "
            f"more than the {max_slippage:g} point safety limit. Use a smaller "
            "offset"
        )


# --------------------------------------------------------------------------
# Market rates
# --------------------------------------------------------------------------


class NoRate(BoxError):
    """A source of rates could not be used."""


class MarketRate(NamedTuple):
    percent: float
    day: date  # published for this day
    basis: str  # the published terms it comes from


@functools.cache
def download(url):
    request = urllib.request.Request(url, headers={"User-Agent": "ibkrbox"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read().decode("utf-8-sig")


def download_treasury(month):
    return download(TREASURY_URL.format(month=month))


def download_haven():
    return download(HAVEN_URL)


def parse_treasury_csv(text):
    """Newest row of Treasury's CSV: its date, and sorted (days, percent).

    Columns are found by name, so Treasury can add maturities."""
    rows = {
        datetime.strptime(row["Date"], "%m/%d/%Y").date(): row
        for row in csv.DictReader(io.StringIO(text))
    }
    if not rows:
        return None, []
    newest = max(rows)
    curve = []
    for name, value in rows[newest].items():
        found = re.fullmatch(r"([\d.]+)\s*(Mo|Month|Yr|Year)s?", (name or "").strip())
        if found and value:
            unit = 365 / 12 if found[2].startswith("Mo") else 365
            curve.append((float(found[1]) * unit, float(value)))
    return newest, sorted(curve)


def parse_haven_csv(text):
    """Newest day of Haven's SPX box rates: its date, and sorted (days, percent).

    Haven compounds daily over a 360-day year. Converted here to the yearly
    compounded rate used everywhere else."""
    rows = [
        (date.fromisoformat(r["date"]), float(r["tenor_days"]), float(r["rate"]))
        for r in csv.DictReader(io.StringIO(text))
        if r["date"] != "meta"  # a line about the file itself
    ]
    if not rows:
        return None, []
    newest = max(day for day, _, _ in rows)
    return newest, sorted(
        (days, ((1 + rate / 360) ** 365 - 1) * 100)
        for day, days, rate in rows
        if day == newest
    )


def interpolate(curve, days):
    if days <= curve[0][0]:
        return curve[0][1]
    for (d0, r0), (d1, r1) in zip(curve, curve[1:]):
        if days <= d1:
            return r0 + (r1 - r0) * (days - d0) / (d1 - d0)
    return curve[-1][1]


def term_name(days):
    """A published term: '3-month', '1.5-month', '2-year'."""
    months = round(days / (365 / 12) * 2) / 2
    if months >= 12 and months % 12 == 0:
        return f"{months / 12:g}-year"
    return f"{months:g}-month"


def describe_basis(curve, days):
    """Which published terms interpolate() uses for this many days."""
    for term, _ in curve:
        if abs(term - days) < 0.5:
            return f"{term_name(term)} rate"
    if days < curve[0][0]:
        return f"{term_name(curve[0][0])} rate, the shortest"
    if days > curve[-1][0]:
        return f"{term_name(curve[-1][0])} rate, the longest"
    below = max(term for term, _ in curve if term < days)
    above = min(term for term, _ in curve if term > days)
    return f"between the {term_name(below)} and {term_name(above)} rates"


def check_curve(name, day, curve, days):
    """Refuse rates that are missing, old, absurd or for shorter terms."""
    if not curve:
        raise NoRate(f"{name} has no rates")
    age = (today() - day).days
    if not 0 <= age <= MAX_RATE_AGE:
        raise NoRate(f"{name} rates are from {day:%d %b %Y}")
    if not all(0 < rate < MAX_RATE for _, rate in curve):
        raise NoRate(f"{name} has a rate outside 0-{MAX_RATE:g}%")
    if days > curve[-1][0] + 31:
        raise NoRate(f"{name} has no rate for {days} days")


def get_treasury_rate(days):
    """Treasury yield for this many days."""
    this_month = today()
    last_month = this_month.replace(day=1) - timedelta(days=1)
    try:
        # Early in a month the new file can still be empty.
        for month in (this_month, last_month):
            day, curve = parse_treasury_csv(download_treasury(f"{month:%Y%m}"))
            if curve:
                break
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise NoRate(f"could not read Treasury rates ({error})") from error
    check_curve("Treasury", day, curve, days)
    return MarketRate(interpolate(curve, days), day, describe_basis(curve, days))


def get_haven_rate(days):
    """SPX box rate for this many days."""
    try:
        day, curve = parse_haven_csv(download_haven())
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise NoRate(f"could not read Haven box rates ({error})") from error
    check_curve("Haven", day, curve, days)
    return MarketRate(interpolate(curve, days), day, describe_basis(curve, days))


def describe_market(days, source="haven"):
    """Treasury and Haven rates for comparison. Never stops the program."""
    lines = [f"Market rates for {days} days:"]
    sources = [("Treasury", get_treasury_rate), ("Haven boxes", get_haven_rate)]
    for name, get in sources[: 2 if source == "haven" else 1]:
        try:
            rate = get(days)
            lines.append(
                f"  {name:11} {rate.percent:.2f}%  ({rate.basis}, {rate.day:%d %b})"
            )
        except NoRate:
            lines.append(f"  {name:11} not available")
    return "\n".join(lines)


def automatic_range(treasury, market, short, worse=None):
    """First and last rate to try around the market rate, in percent.

    Starting too good only costs time, so a loan starts at Treasury if that is
    even lower. The end is tied to the market rate alone: a wide gap to Treasury
    is a reason for care, not for paying more."""
    worse = END_WORSE if worse is None else worse
    if short:
        return min(treasury, market - START_BETTER), market + worse
    return market + START_BETTER, market - worse


def get_market_rate(days, premium=TREASURY_SPREAD, source="haven"):
    """The Treasury yield and the box market rate, both in percent.

    Haven publishes real box rates, but is one small company's file. So it is
    only used when Treasury plus the premium roughly agrees. When they do not,
    there is no way to tell which is wrong, and the user has to decide."""
    treasury = treasury_error = None
    try:
        treasury, day, _ = get_treasury_rate(days)
        expected = treasury + premium
        print(
            f"Treasury {treasury:.2f}% {premium:+.2f} premium = {expected:.2f}% "
            f"({day:%d %b})"
        )
    except NoRate as error:
        treasury_error = error
    if source == "haven":
        try:
            haven, day, _ = get_haven_rate(days)
        except NoRate as error:
            print(f"WARNING: not using Haven: {error}")
        else:
            print(f"Haven box rate {haven:.2f}% ({day:%d %b})")
            if treasury is None:
                raise BoxError(
                    f"the Haven rate could not be checked: {treasury_error}. "
                    "Use --rate or --limit"
                )
            if abs(haven - expected) > MAX_RATE_DISAGREEMENT:
                raise BoxError(
                    f"Haven ({haven:.2f}%) and Treasury plus premium "
                    f"({expected:.2f}%) are more than {MAX_RATE_DISAGREEMENT:g} "
                    "points apart, so one may be wrong. Look at recent trades and use "
                    "--rate or --limit"
                )
            print(f"They are {abs(haven - expected):.2f} points apart: using Haven")
            return treasury, haven
    if treasury is None:
        raise BoxError(f"{treasury_error}. Use --rate or --limit")
    print("Using Treasury plus premium, which is only a rough guide")
    return treasury, expected


# --------------------------------------------------------------------------
# Interactive Brokers: lookups
# --------------------------------------------------------------------------


def get_ib(ip, port, acc=""):
    ib = IB()
    try:
        ib.connect(ip, port, clientId=19, timeout=20, account=acc)
    except (OSError, TimeoutError) as error:
        raise BoxError(
            f"could not connect to TWS/Gateway at {ip}:{port} "
            f"({error or type(error).__name__}). Check that it is version 10.50.1 or "
            "later, that the API is enabled, and that this computer is in its "
            "Trusted IPs"
        ) from error
    return ib


def get_last(ib, con, dur="3600 S", bar="1 min"):
    ib.reqMarketDataType(3)
    bars = ib.reqHistoricalData(
        con,
        endDateTime="",
        durationStr=dur,
        barSizeSetting=bar,
        whatToShow="TRADES",
        useRTH=False,
    )
    if bars:
        return float(bars[-1].close)
    if "D" not in dur:
        return get_last(ib, con, dur="4 D", bar="1 day")
    return math.nan


def qualify_spx(ib):
    spx = ib.qualifyContracts(Index("SPX", "CBOE"))[0]
    if spx is None:
        raise BoxError("IBKR did not recognise the SPX index")
    return spx


def get_spx_dates(ib):
    """The dates IBKR lists monthly SPX options under, from tomorrow on.

    These are last trading days. The options settle at the next day's open, so a
    box that expires on Friday 17 December is listed under Thursday the 16th."""
    spx = qualify_spx(ib)
    chains = ib.reqSecDefOptParams(spx.symbol, "", spx.secType, spx.conId)
    for chain in chains:
        if chain.tradingClass == "SPX" and chain.exchange == "SMART":
            dates = sorted(e for e in chain.expirations if parse_expiry(e) > today())
            if dates:
                return dates
    raise BoxError("IBKR lists no monthly SPX options")


def get_expiry(ib, months):
    """IBKR's date for the monthly SPX box closest to this many months away."""
    return min(get_spx_dates(ib), key=lambda e: abs(months * 30 - days_to(e)))


def find_ibkr_date(ib, expiry):
    """IBKR's date for the monthly SPX options that expire on `expiry`.

    IBKR's own date is accepted too. get_real_expiry() checks the result."""
    wanted = parse_expiry(expiry)
    dates = get_spx_dates(ib)
    for listed in reversed(dates):
        # a holiday can make it more than one day
        if 0 <= (wanted - parse_expiry(listed)).days <= 3:
            return listed
    near = sorted(dates, key=lambda e: abs((wanted - parse_expiry(e)).days))[:4]
    raise BoxError(
        f"IBKR lists no monthly SPX options expiring on {expiry}. The closest stop "
        f"trading on {', '.join(sorted(near))}, and expire the next trading day"
    )


def get_real_expiry(options):
    """The expiry in SPX option symbols such as 'SPX   271217C07000000'."""
    found = {
        match[1] if (match := re.match(r"SPXW? +(\d{6})[CP]", o.localSymbol)) else None
        for o in options
    }
    if len(found) != 1 or None in found:
        raise BoxError(
            "could not read the expiry from IBKR's option symbols: "
            f"{[o.localSymbol for o in options]}"
        )
    return f"20{found.pop()}"


def get_expiry_es(ib, months):
    details = ib.reqContractDetails(Future("ES", exchange="CME"))
    futures = sorted(d.realExpirationDate for d in details)
    for expiry in futures[: int(months / 3) + 2]:
        es = ib.qualifyContracts(Future("ES", expiry, "CME"))[0]
        if es is None:
            continue
        chains = ib.reqSecDefOptParams(es.symbol, "CME", es.secType, es.conId)
        for chain in chains:
            if chain.tradingClass != "EW":
                continue
            for candidate in sorted(chain.expirations):
                if (parse_expiry(candidate) - today()).days >= max(1, months * 30):
                    return candidate
    raise BoxError("no ES expiry found, pass one with --expiry")


def width_from_amount(amount, is_future=False):
    """Distance between the strikes for a box that repays `amount`."""
    width = amount / (50 if is_future else 100)
    if width <= 0 or width % 10:
        raise BoxError(
            f"--amount must be a multiple of {500 if is_future else 1000}"
        )
    return int(width)


def parse_pair(text):
    """'7000/8000' as two strikes."""
    found = re.fullmatch(r"(\d+)/(\d+)", text)
    if not found or int(found[1]) >= int(found[2]):
        raise BoxError(f"--pair must look like 7000/8000, got {text!r}")
    return int(found[1]), int(found[2])


def get_strikes(ib, amount, is_future=False):
    price = get_last(ib, qualify_spx(ib))
    print(f"SPX last price: {price:.2f}")
    if math.isnan(price) or price < 100:
        raise BoxError("no SPX price available, pass --s1 and --s2")
    width = width_from_amount(amount, is_future)
    strike = int(price / 100) * 100
    if width <= 200:
        return strike, strike + width
    rest = width % 200
    half = (width - rest) // 2
    return strike - half, strike + half + rest


# --------------------------------------------------------------------------
# Interactive Brokers: the box itself
# --------------------------------------------------------------------------


def build_box(ib, expiry, strike1, strike2, short=False, is_future=False):
    """The combo contract, and its legs as (action, option) pairs."""
    symbol = "ES" if is_future else "SPX"
    exchange = "CME" if is_future else "SMART"
    # in the order K1 call, K1 put, K2 call, K2 put
    actions = ["BUY", "SELL", "SELL", "BUY"]
    if short:
        actions = ["SELL", "BUY", "BUY", "SELL"]

    kind, trading_class = (FuturesOption, "EW") if is_future else (Option, "SPX")
    wanted = [
        kind(symbol, expiry, float(k), right, exchange, tradingClass=trading_class)
        for k in (strike1, strike2)
        for right in ("C", "P")
    ]
    options = ib.qualifyContracts(*wanted)
    missing = [f"{w.strike:g}{w.right}" for w, o in zip(wanted, options) if not o]
    if missing or len(options) != 4:
        raise BoxError(
            f"IBKR lists no {symbol} option (class {trading_class}) for {expiry} "
            f"{', '.join(missing)}. Check the expiry and strikes"
        )
    legs = [
        ComboLeg(conId=o.conId, ratio=1, action=a, exchange=exchange)
        for o, a in zip(options, actions)
    ]
    bag = Contract(
        symbol=symbol,
        secType="BAG",
        exchange=exchange,
        currency="USD",
        comboLegs=legs,
    )
    return bag, list(zip(actions, options))


def check_market_open(ib, option):
    """Refuse to start while the market is closed.

    TWS would hold the order, and the price would walk to its worst without
    anyone seeing it."""
    details = ib.reqContractDetails(option)
    sessions = details[0].liquidSessions() if details else []
    if not sessions:
        raise BoxError("IBKR sent no trading hours, so nothing was sent")
    if any(s.start <= now() < s.end for s in sessions):
        return
    opens = min((s.start for s in sessions if s.start > now()), default=None)
    when = f" It opens {opens.astimezone():%a %d %b %H:%M %Z}." if opens else ""
    raise BoxError(f"the market is closed, so nothing was sent.{when}")


def filled_quantity(trade):
    return max(trade.filled(), trade.orderStatus.filled or Decimal(0))


def wait_for_end(ib, trade, seconds):
    """Wait until the order has ended. False if it is still open."""
    waited = 0.0
    while not trade.isDone():
        if trade.isUncertain() or waited >= seconds:
            return False
        ib.sleep(0.5)
        waited += 0.5
    return True


def cancel_and_confirm(ib, trade):
    """Cancel, and do not return until TWS says the order has ended."""
    try:
        ib.cancelOrder(trade.order)
        if wait_for_end(ib, trade, CANCEL_TIMEOUT):
            ib.sleep(1)  # let a last-moment fill arrive
            return
    except ConnectionError:
        pass
    raise BoxError(
        "TWS did not confirm that the order was cancelled. IT MAY STILL BE LIVE: "
        "check it in TWS before placing another one. Filled so far, as far as "
        f"known: {filled_quantity(trade):g} of {trade.order.totalQuantity:g}"
    )


def work_order(ib, bag, prices, quantity, acc="", timeout=20, describe=str):
    """Send one order and walk its price along `prices` until it fills.

    The same order is modified at each step. Cancelling and sending a new one
    could fill both."""
    order = LimitOrder("BUY", quantity, prices[0], account=acc, tif="DAY")
    trade = None
    try:
        for price in prices:
            order.lmtPrice = price
            print(f"limit {describe(price)}, waiting {timeout}s...")
            trade = ib.placeOrder(bag, order)
            if wait_for_end(ib, trade, timeout) or trade.isUncertain():
                break
    finally:
        # also runs on Ctrl-C
        if trade is not None and not trade.isDone():
            print("not completely filled, cancelling the rest...")
            cancel_and_confirm(ib, trade)
    return trade
