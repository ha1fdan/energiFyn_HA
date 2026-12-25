# Energi Fyn for Home Assistant

Unofficial custom integration that reads your electricity consumption from Energi Fyn,
the same data the Energi Fyn app shows. Not affiliated with or endorsed by Energi Fyn.

## Install (HACS)

1. HACS → ⋮ → Custom repositories → add this repo as type **Integration**.
2. Install **Energi Fyn**, restart Home Assistant.
3. Settings → Devices & services → Add integration → **Energi Fyn**, and log in with the
   email and password from the app. The password is not stored, only a refresh token.

## Energy tab

The integration imports **hourly long-term statistics** with the real hour each kWh was used,
backfilled 30 days on first run:

| Statistic | Unit |
|---|---|
| `energi_fyn:<meter>_consumption` | kWh |
| `energi_fyn:<meter>_cost` | DKK (incl. VAT, as Energi Fyn bills it) |

Settings → Dashboards → Energy → **Electricity grid** → *Add consumption*:
1. Choose the statistic **"Elmåler consumption"** (not a sensor).
2. Under cost, pick **"Use an entity tracking the total costs"** and choose **"Elmåler cost"**.

These are statistics, not entities, on purpose. The data arrives about a day late, so entity
states would be recorded at the wrong time. Statistics are stamped with the real hour.

## Sensors (per meter)

Latest published day: consumption, cost, average price (DKK/kWh), peak hour (kWh, with the hour)
· last 7 days: consumption, cost · this month and last month: consumption, cost, benchmark
(kWh for similar homes) and % above/below benchmark · last meter reading, estimated annual
consumption, current electricity product and its price.

Disabled by default (enable them if you want them): home area, residents, heating, electric cars.

### Electricity price

**Electricity price** (DKK/kWh) is your price right now for your own agreement, the same number
the app shows: spot price plus fees and tariffs, VAT included. It changes on the hour. The
attributes have the parts (`spot`, `fees`), the `level` (Low/Mid/High), today's min/max/average,
and the hours as lists: `today`, `tomorrow` (published around 13:00) and `forecast`, which runs
up to a week ahead with a `confidence` per hour. The lists are not saved to history.

### Cost of a smart plug or other device

Under **Settings → Devices & services → Energi Fyn → Configure**, pick energy sensors (kWh or
Wh), for example a smart plug's total energy. Each one gets two things:

- **A cost history in DKK** (statistic `energi_fyn:cost_<entity id>`, named "… cost"): the
  device's hourly kWh from Home Assistant's own history x Energi Fyn's price for that hour. It
  is filled in back to when the device has history (up to a year) and kept up to date on every
  poll. Show it per day, week or month with a **Statistics graph** or **Statistic** card.
  Hours are priced with the published hourly price; for older hours the integration asks
  Energi Fyn for that day, or falls back to the price you were billed once that day is
  final. Recent days are redone on each poll, so late prices fill in by themselves.
- **An Electricity cost sensor** (DKK) on the same device: the total so far. It is the cost
  history above plus what the device has used since the last priced hour, at the current
  hour's price, so it moves live and always agrees with the history.
- **An Electricity cost this month sensor** (DKK): the same, counted from local midnight on
  the 1st. It starts again at 0 each month.

Home Assistant's Energy dashboard only shows cost for the grid connection, not per device.

Not imported on purpose: the account address, contacts (contain CPR numbers) and broadband status.

## Limitations

- Energi Fyn publishes consumption about a day late. Consumption is never live and today is
  never shown. The price sensor and device cost sensors are live.
- Hourly data is imported as history, so the Energy dashboard fills in after each poll
  (every 3 h), not in real time.
- On the autumn DST change the API omits one hour; that hour is simply absent.
- The API is private and may change without notice.

## Development

```
python -m venv .venv && .venv/bin/pip install pytest-homeassistant-custom-component
.venv/bin/pytest
EF_USER=... EF_PASS=... python3 scripts/try_login.py   # live smoke test
```

## License

Code is MIT licensed, see [LICENSE](LICENSE). "Energi Fyn" and its logo
(`custom_components/energi_fyn/brand/icon.png`) belong to Energi Fyn and are not covered by that
license; they are used only to identify the service this integration talks to.
