import logging
import math

import click
import click_log

from . import ibkrbox as box

logger = logging.getLogger(__name__)
click_log.basic_config(logger)

CONTEXT_SETTINGS = dict(
    help_option_names=["-h", "--help"], auto_envvar_prefix="IBKRBOX"
)


@click.command(context_settings=CONTEXT_SETTINGS)
@click_log.simple_verbosity_option(logger)
@click.option(
    "-i",
    "--ip",
    default="localhost",
    help="ip address or hostname of IBKR tws or gateway",
    type=str,
)
@click.option(
    "-p",
    "--port",
    default=7496,
    show_default=True,
    help="port of IBKR tws or gateway",
    type=int,
)
@click.option("--s1", help="first (lower) strike", type=float)
@click.option("--s2", help="second (higher) strike", type=float)
@click.option("-r", "--rate", help="rate to use, percent, compounded yearly", type=float)
@click.option("-a", "--amount", help="amount repaid, per --quantity", type=int)
@click.option("-m", "--months", help="duration in months", type=click.IntRange(min=0))
@click.option("-e", "--expiry", help="contract expiry to use, YYYYMMDD", type=str)
@click.option("--acc", default="", help="account id to use", type=str)
@click.option("-l", "--limit", help="limit price (the sign is ignored)", type=float)
@click.option(
    "-t",
    "--timeout",
    default=20,
    show_default=True,
    help="seconds to wait at each price",
    type=click.IntRange(min=1),
)
@click.option(
    "--offset",
    help="how far to give way from the limit price, at most, to get filled",
    type=float,
)
@click.option(
    "--rate-offset",
    help="same as --offset but in percentage points of rate: 0.25 goes from 4.50% "
    "to 4.75% when borrowing, to 4.25% when lending. Without --rate or --limit: how "
    f"far past the market rate to go  [default then: {box.END_WORSE}]",
    type=click.FloatRange(min=0, max=box.MAX_RATE_SLIPPAGE),
)
@click.option(
    "--step",
    default=float(box.DEFAULT_STEP),
    show_default=True,
    help="how much to change the price at a time with --offset or --rate-offset. "
    "Multiples of 0.01, or of 0.05 with --es",
    type=float,
)
@click.option(
    "--source",
    help="where the rate comes from when neither --rate nor --limit is given. "
    "haven: published SPX box rates, checked against Treasury plus --premium. "
    "treasury: only Treasury plus --premium  [default: haven]",
    type=click.Choice(["haven", "treasury"]),
)
@click.option(
    "--premium",
    help="percentage points boxes are expected to be above Treasury"
    f"  [default: {box.TREASURY_SPREAD}]",
    type=click.FloatRange(min=-1, max=5),
)
@click.option(
    "--pair",
    help="strikes to use when --amount is a multiple of their width, as several "
    "boxes if needed. The default is the pair Cboe market makers quote  "
    f"[default: {box.QUOTED_STRIKES[0]}/{box.QUOTED_STRIKES[1]}]",
    type=str,
)
@click.option(
    "-q",
    "--quantity",
    default=1,
    show_default=True,
    help="num contracts",
    type=click.IntRange(min=1),
)
@click.option("--short", help="sell the box to borrow", is_flag=True)
@click.option("--es", help="use ES options", is_flag=True)
@click.option("--execute", help="send order for execution", is_flag=True)
@click.option(
    "-y", "--yes", help="with --execute: do not ask for confirmation", is_flag=True
)
def cli(**options):
    """Construct a Box Spread using SPX or ES options.
    Use "execute" option to send order for execution.
    """
    try:
        run(**options)
    except box.BoxError as error:
        raise click.ClickException(str(error)) from error
    except ConnectionError as error:
        raise click.ClickException(
            f"lost the connection to TWS ({error}). Check in TWS for an open order"
        ) from error


def run(
    ip, port, s1, s2, rate, amount, months, expiry, limit, quantity, short, es,
    execute, acc, timeout, offset, rate_offset, step, premium,
    source, pair, yes,
):  # fmt: skip
    if limit is not None and rate is not None:
        raise click.UsageError("pass --limit or --rate, not both")
    if limit is not None or rate is not None:
        if premium is not None or source is not None:
            raise click.UsageError(
                "--premium and --source are for the automatic rate, not with --rate "
                "or --limit"
            )
    if premium is None:
        premium = box.TREASURY_SPREAD
    tick = box.tick_for_step(step, es)
    if offset is not None and rate_offset is not None:
        raise click.UsageError("pass --offset or --rate-offset, not both")
    if offset is not None and limit is None and rate is None:
        raise click.UsageError(
            "--offset needs --rate or --limit. Use --rate-offset for the automatic rate"
        )
    if limit == 0:
        raise click.UsageError("--limit cannot be 0")
    if months is None and expiry is None:
        raise click.UsageError("pass --expiry, or --months to find one")
    if expiry:
        box.days_to(expiry)
    if (s1 is None or s2 is None) and amount is None:
        raise click.UsageError("pass --s1 and --s2, or --amount")
    if amount is not None:
        width = box.width_from_amount(amount, es)
        if s1 is not None and s2 is None:
            s2 = s1 + width
        elif s2 is not None and s1 is None:
            s1 = s2 - width
        elif s1 is not None and s2 - s1 != width:
            raise click.UsageError(
                f"strikes {s1:g}/{s2:g} do not match --amount {amount}, "
                f"which needs them {width} apart"
            )
    if pair is not None and (es or amount is None or s1 is not None):
        raise click.UsageError("--pair needs --amount, without --s1, --s2 or --es")
    if s1 is None and not es:
        low, high = box.parse_pair(pair) if pair else box.QUOTED_STRIKES
        if width % (high - low) == 0:
            s1, s2 = low, high
            quantity *= width // (high - low)
            if not pair:
                print(
                    f"Strikes {low}/{high}: the pair quoted at Cboe since "
                    f"{box.QUOTED_SINCE}. Check that it still is: {box.QUOTED_URL}"
                )
        elif pair:
            raise click.UsageError(
                f"--amount must be a multiple of {(high - low) * 100} for {pair}"
            )
    if s1 is not None and s1 >= s2:
        raise click.UsageError("--s1 must be lower than --s2")

    ib = box.get_ib(ip, port, acc)
    try:
        if es:
            listed = expiry or box.get_expiry_es(ib, months)
        elif expiry:
            listed = box.find_ibkr_date(ib, expiry)
        else:
            listed = box.get_expiry(ib, months)
        if s1 is None:
            s1, s2 = box.get_strikes(ib, amount, es)
        width = s2 - s1
        bag, legs = box.build_box(ib, listed, s1, s2, short, es)
        real = listed if es else box.get_real_expiry([option for _, option in legs])
        if expiry and expiry not in (listed, real):
            raise box.BoxError(
                f"asked for expiry {expiry}, but IBKR's options expire on {real}"
            )
        expiry = real
        days = box.days_to(expiry)
        max_slippage = box.MAX_RATE_SLIPPAGE
        if limit is None:
            if rate is None:
                treasury, market = box.get_market_rate(days, premium, source or "haven")
                rate, end = box.automatic_range(treasury, market, short, rate_offset)
                print(f"Going from {rate:.2f}% to {end:.2f}%")
                rate_offset = abs(end - rate)
                # the end is tied to the market, so a low start is no danger
                max_slippage = max(max_slippage, rate_offset)
            limit = box.price_from_rate(rate, width, days)
        limit = -abs(limit) if short else abs(limit)
        if rate_offset is not None:
            if rate is None:
                rate = box.rate_from_price(limit, width, days)
            offset = box.offset_from_rate(
                limit, rate, rate_offset, width, days, tick
            )
        prices = box.price_ladder(limit, offset, step, tick)
        box.check_prices(prices, width, days, tick, max_slippage)

        multiplier = 50 if es else 100

        def describe(price):
            return (
                f"{price:.2f} = {box.rate_from_price(price, width, days):.2f}% APR "
                f"({box.simple_rate_from_price(price, width, days):.2f}% simple)"
            )

        print(f"\n{quantity} x {bag.symbol} {s1:g}/{s2:g} box, {expiry}, {days} days")
        for action, option in legs:
            print(f"  {action:4} {option.strike:g} {option.right}")
        if len(prices) > 1:
            print(f"Start: {describe(prices[0])}")
            print(f"End:   {describe(prices[-1])}")
            minutes = math.ceil(len(prices) * timeout / 60)
            print(
                f"Steps: {len(prices)} prices, {step:.2f} apart, {timeout}s each, "
                f"up to {minutes} min"
            )
            print("Prices to try, with APR:")
            print(box.list_prices(prices, width, days))
        else:
            print(f"Limit: {describe(prices[0])}")
        print(box.describe_market(days, source or "haven"))
        cash = abs(prices[0]) * multiplier * quantity
        end_cash = abs(prices[-1]) * multiplier * quantity
        owed = width * multiplier * quantity
        verbs = ("Borrow", "Repay") if short else ("Lend", "Receive")

        def at_end(amount):
            return f" ({amount:,.2f} at the end price)" if len(prices) > 1 else ""

        owed = box.Decimal(str(owed))
        due = f"{box.parse_expiry(expiry):%d %b %Y}"
        length = box.describe_length(expiry)
        print()
        print(f"{verbs[0] + ':':9} {cash:,.2f}{at_end(end_cash)}")
        print(f"{verbs[1] + ':':9} {owed:,.2f} on {due}, in {length} ({days} days)")
        print(f"Interest: {owed - cash:,.2f}{at_end(owed - end_cash)}")
        print("Amounts and rates are before commissions.")

        if not execute:
            print("\nNothing was sent. Add --execute to send the order.")
            return
        print()
        box.check_market_open(ib, legs[0][1])
        if not yes:
            click.confirm(f"Send this order to TWS at {ip}:{port}?", abort=True)
            # the answer can come much later, so make sure nothing has changed
            box.check_market_open(ib, legs[0][1])
            if box.days_to(expiry) != days:
                raise box.BoxError("the date has changed, so nothing was sent")
        trade = box.work_order(ib, bag, prices, quantity, acc, timeout, describe)
        filled = box.filled_quantity(trade)
        if not filled:
            status = trade.orderStatus.status
            check = "" if status == "Cancelled" else ". Check it in TWS"
            print(f"Nothing filled. Order status: {status}{check}")
            return
        average = trade.orderStatus.avgFillPrice
        at = f" at {describe(average)}" if average else ""
        print(f"Filled {filled:g} of {quantity}{at}")
    finally:
        ib.disconnect()
