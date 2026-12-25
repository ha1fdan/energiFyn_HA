# Energi Fyn app API (iOS app 3.4.9, captured with mitmproxy)

## Login: OIDC authorization code + PKCE, no MitID needed for email/password accounts
- `GET accounts.forsyningslogin.dk/connect/authorize` (`client_id=ef-app`,
  `redirect_uri=energifyn://authorize`, `scope=openid profile customer offline_access`,
  `prompt=login`, S256 challenge) → 302 to `/login`.
- `POST /login` form: `Username`, `Password`, `ReturnUrl`, `button`, `__RequestVerificationToken`.
  Success returns an HTML page with `<meta http-equiv="refresh" content="0;url=/connect/authorize/callback?...">`;
  wrong credentials return the form again (no meta refresh).
- That callback 302s to `energifyn://authorize?code=...&state=...`.
- `POST /connect/token` (`grant_type=authorization_code`, `client_id`, `client_secret` (public, in the app),
  `code_verifier`, `redirect_uri`, `code`) → `access_token` (1 h), `refresh_token`.
- `grant_type=refresh_token` works and **rotates the refresh token on every use**.
- `GET efprofileservice.azurewebsites.net/api/customers` → customer numbers.
- `GET efprofileservice.azurewebsites.net/api/customers/{cid}/o2-token` (Bearer access token)
  → a 30-day JWT. **This is the Bearer token for webapi.**

## webapi.energifyn.dk/api/v4 (headers: Bearer, `Client-Identity: APP_EF/3.4.9/production`, `X-App-Version`)
- `GET /customers/{cid}/estate` → estates with `meters[]`.
- Meter id in URLs is `{number}-{installationId}`.
- `POST /customers/{cid}/estates/{estateId}/meters/{meterId}/consumption/detail`
  `{startDate, endDate, aggregateFactor: Hourly|Daily, displayType: Daily|Monthly}`
  → `period{consumption, price, ...}`, `consumptionValues[]{date, meassurements[{kWh}], price, isEstimatedMeassurement}`.
  Dates are local Danish time without offset. Today → HTTP 500 "Consumption could not be found".
- `POST /customers/{cid}/estate/{estateId}/installations/{installationId}/marketandfeeprices?includeForecast=true|false`
  body `{"date": "YYYY-MM-DDT00:00:00.000Z"}` (local midnight with a literal `Z`, as the app sends it)
  → hourly list from that midnight: `dateTimeOffset`, `marketPrice{elements[{price,name}],totalPrice}`,
  `feesPrice{elements[{price,tarifArt,name}],totalPrice}`, `totalPrice`, `totalPricePowerFeeDeducted`,
  `priceLevelIndicator` (Low/Mid/High), `isVatIncluded`, `confidence`. Prices are øre/kWh incl. VAT.
  `confidence` is `Actual` for published hours (today, and tomorrow after ~13:00), then `High`/`Medium`/`Low`
  for the forecast (market element named `Forecast DK1`). Without forecast: just the published day(s);
  with forecast: 8 days (192 rows). The whole-øre `totalPrice` is rounded; sum the elements for precision.
  Found in app 3.6.0 (Hermes bundle, `efAPI.consumptionprice.marketandfeeprices`); the app caches the
  answer in AsyncStorage, so it rarely shows up in a capture.
- `POST /area/{area}/marketprices?includeForecast=…` (same body) is the guest/logged-out spot price per area.
