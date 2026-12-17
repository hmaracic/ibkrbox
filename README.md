# ibkrbox
Constructs a Box Spread combo order for SPX or ES futures option, only required arguments are amount you want to lend or borrow , and for how many months.

This utility will automatically look up current treasury rates, and add .30 to get the yield rate. This will be used to calculate limit price. rate or limit price can be overridden as needed.

It can also automatically calculate the right strikes and spread, with approximate expiry for given duration. All of these can be overridden as needed.

This utility is easy to install and use with existing IBKR TWS or gateway session. Just make sure to enable API access in the GUI of IBKR TWS or gateway.

Please file a issue if you notice any problem(s).

## Installation
Needs Python 3.11 or later, and TWS or IB Gateway 10.50.1 or later.
```code
python3 -m venv venv
source venv/bin/activate
pip install git+https://github.com/hmaracic/ibkrbox
```
In TWS, under Global Configuration > API > Settings, enable "ActiveX and Socket Clients". If TWS runs on another computer, also untick "Allow connections from localhost only" and add this computer to Trusted IPs.

Do not use `pip install ibkrbox`: that installs the original 0.6.0 from PyPI, without the fixes below.

## Usage

```code
ibkrbox -h
```

Nothing is sent unless you add `--execute`. The default port, 7496, is normally the live account; paper trading is normally `-p 7497`.

### 1. Lend: SPX box that repays 50K in about 4 months
```code
ibkrbox -a 50000 -m 4
```

### 2. Same, with options on ES futures
```code
ibkrbox -a 50000 -m 4 --es
```

### 3. Borrow, choosing the strikes, expiry and price
```code
ibkrbox --short --s1 7000 --s2 8000 -e 20270319 -l 989 --offset 0.5
```
This starts at 989.00 and gives way to 988.50 at most.

### 4. Borrow, starting from a rate and giving way by a rate
```code
ibkrbox --short --s1 7000 --s2 8000 -e 20270319 --rate 4.5 --rate-offset 0.25
```
This starts at 4.50% and goes to 4.75% at most. When lending, it goes down to 4.25% instead. `--rate-offset` also works with `--limit`, and with the automatic Treasury rate. The price moves 0.05 at a time, so long terms take many steps: the summary shows how many and how long that can take. Use `--step` to change that: larger is faster, smaller can get a slightly better price. SPX boxes allow steps down to 0.01. The last price is always tried, even if the last step is shorter.

## How rates are calculated
`price = width / (1 + rate) ^ (days / 365)`, where `days` are calendar days from today (in New York) to expiry. This is the EU APR convention, before commissions. The simple, non-compounded rate is shown next to it for comparison with sites that use that.

Without `--rate` or `--limit`, the rate is the Treasury yield for that term plus 0.30, or plus `--premium`. That is a rough guide: check it against recent trades.

## Safety checks
The tool does not send orders outside regular trading hours, because the price would give way with nobody there to fill it. It also refuses a price that implies more than 15% a year, an offset over 5% of the price, and an offset that moves the rate by more than 1 percentage point.

With `--execute` it keeps a single order and changes its price, so two orders are never live at once. If TWS does not confirm the final cancel, it says so: check TWS before trying again.

## Changes in 0.7.0
- Uses `ib_async` 3.x instead of the abandoned `ib_insync`, and no longer needs pandas or numpy.
- `--offset` no longer goes one tick too far, and no longer tries a second price when it is not used.
- Days to expiry are no longer one too few.
- Treasury rates are read by column name and interpolated.
- The rate shown always belongs to the price shown.
- `--limit` with `--rate`, and strikes that do not match `--amount`, are now errors.

## Tests
```code
pip install -e ".[test]"
pytest
```
