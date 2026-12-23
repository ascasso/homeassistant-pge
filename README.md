# Portland General Electric (PGE) Energy for Home Assistant

![PGE Energy for Home Assistant — imports Portland General Electric usage, cost, billing, Time of Day pricing, and outdoor temperature into the Home Assistant Energy dashboard and a first-party /pge panel](./assets/readme/hero.svg)

Home Assistant custom integration for **Portland General Electric (PGE)** — imports your energy usage, billing, and Time of Day pricing into the HA Energy dashboard and a first-party `/pge` panel, using PGE's own in-house portal GraphQL API (not Opower, not HTML scraping).

> **Not Pacific Gas & Electric (PG&E).** This is for [Portland General Electric](https://portlandgeneral.com/) in Oregon. It does **not** work with California PG&E / Opower integrations.
>
> **Unofficial:** Accounts without MFA run unattended on the stored password. Accounts where PGE texts a sign-in code sign in interactively in Home Assistant and renew with a device-bound session. CAPTCHA and other verification methods are not supported (fail closed). The portal API is unofficial and may change without notice. Not affiliated with or endorsed by Portland General Electric.

**Supported on Home Assistant 2026.11 and later.** Older versions down to 2026.7.0 may still install and work, but they are not tested or supported.

---

<!-- ha-marketplace:exclude-start -->

## Installation

The version offered matches the latest GitHub Release, e.g. `0.15.1`.

### Marketplace (recommended)

From Home Assistant 2026.11, HACS is built in as the Marketplace.

1. Settings → **Marketplace** → **Add from link** (upper-right corner). The Marketplace asks you to connect GitHub if you have not done so yet; keep it connected, because the Marketplace looks for new releases of this repository only while GitHub is connected (see [Updating](#updating)).
2. Under **GitHub link**, enter `https://github.com/ascasso/homeassistant-pge` and select **Add**. If it asks for a **Type**, choose **Integration** and select **Add** again.
3. Open **Portland General Electric Energy Usage**, select **Install**, review the version in the dialog, and select **Install** again.
4. The integration setup page opens when the installation is complete. If a repair under Settings → System → Repairs asks for a restart, restart Home Assistant first.

### Manual

1. Copy `custom_components/pge_energy` into `config/custom_components/`.
2. Restart Home Assistant.

### Updating

A new release shows up at the top of the Settings page and under Settings → System → **Updates**, with the release notes from your installed version up to the new one. Install it from there.

- The Marketplace checks a repository added from a link when Home Assistant starts and every 48 hours, and only while a GitHub account is connected to it. If no update appears, check that GitHub is still connected.
- If a repair under Settings → System → Repairs asks for a restart after the update, restart Home Assistant.
- Reload an open `/pge` page once after the restart.
- Update through the Marketplace. Do not remove the integration and add it again: removing it deletes its imported history (see [Removal](#removal)). An update keeps your history and settings.
- A manual install is updated by copying the new `custom_components/pge_energy` over the old one and restarting Home Assistant.

<!-- ha-marketplace:exclude-end -->

## Setup

1. Settings → Devices & Services → **Add Integration** → _Portland General Electric Energy Usage_.
2. Enter PGE **email**, **password**, and **account number** (one entry per account).
3. The same login can own multiple entries with different account numbers; each entry keeps its own credentials.
4. What happens next depends on the account:
   - **No MFA:** the password is stored in the entry, and the integration logs in with it unattended, as before.
   - **SMS verification:** if PGE texts you a code, enter all six digits, including leading zeroes, in Home Assistant. If the challenge expires, start sign-in again. Enter codes only in the sign-in form, never in a message or a log. The password is then **not** stored: Home Assistant is registered as a device and renews with a device-bound refresh token. When that token expires or is revoked, use the reauthentication prompt under **Settings → Devices & services** or **Configure → Update credentials**. Do not delete the entry to sign in again.
   - CAPTCHA and other challenges stop setup (fail closed).
5. After setup, the first sync downloads history in the background: hourly for the last 365 days, then daily and monthly back to 2019 by default (Configure → Sync settings). The panel's sync pill shows the progress (open it for the full Sync and diagnostics view); it can take a while.

**Upgrading an existing entry?** Nothing to do: an entry from an earlier version keeps its stored password and keeps logging in unattended. If PGE later turns on SMS verification for the account, the next background login stops at the challenge without retrying (one text at most), the integration asks you to sign in again, and polls go on with the refresh token meanwhile. Signing in again with the code moves the entry to a device-bound session and removes the stored password.

For an account without MFA, the PGE email, password and refresh token are stored unencrypted in Home Assistant's config entry file (`.storage/core.config_entries`), which is part of every Home Assistant backup. Keep backups encrypted and use a PGE password you use nowhere else. For an account with SMS verification, the entry holds the email, the session tokens and the confirmed device key, never the password or the SMS code. Details: [SECURITY.md](SECURITY.md#credentials-at-rest).

Setup validates connectivity with an hourly request for yesterday, then the first sync backfills history.

---

## The panel

A first-party Home Assistant panel at `/pge` — usage, cost, outdoor temperature, billing, programs, Time of Day pricing, and live sync progress for all configured accounts.

![PGE panel At a glance — yesterday and week kWh and cost, statement cycle, since-statement, PGE estimates, amount due (values redacted)](./assets/readme/panel-glance.png)
_At a glance — yesterday and week totals, statement and since-statement sums, PGE's own open-cycle estimates, amount due. Click any KPI tile to copy its value._

![PGE panel Usage — hourly kWh bars with cost overlay, range accounting and breakdown tables (values redacted)](./assets/readme/panel-usage.png)
_Usage — hourly kWh bars with a cost series, grid flow for solar accounts, plus Range accounting and per-hour breakdown tables._

<p align="center">
  <img src="./assets/readme/panel-analytics.png" width="49%" alt="PGE panel Analytics — weather vs usage scatter and cost intelligence (values redacted)">
  <img src="./assets/readme/panel-billing.png" width="49%" alt="PGE panel Billing — balance, statement, lifetime totals, bill PDF link, programs (values redacted)">
  <br><em>Analytics — weather vs usage and cost intelligence · Billing — balance, statements, billed vs paid, bill PDFs.</em>
</p>

---

## What it does

![How PGE Energy syncs into Home Assistant — login, tiered import, billing/TOD sync, then Energy dashboard and /pge panel](./assets/readme/workflow.svg)

- **Hourly → daily → monthly usage history** (kWh, cost, outdoor temperature) imported into HA Energy statistics, with tiered backfill of your full account history.
- **Dual-published data**: every series is both a `sensor.pge_*` entity and a `pge_energy:*` statistic, so it works in the Energy dashboard, History, and the entity Statistics graph.
- **Time of Day pricing hub** — current E-TOU period/rate KPIs, next-transition countdown, weekly schedule grid (Sun–Sat × 24h Pacific), usage bucketed by period, and a local TOD imported-energy estimate that compares TOD pricing to Basic rates.

![Time of Day pricing hub — period KPIs, schedule grid, usage by period, TOD vs Basic estimate](./assets/readme/tod-hub.svg)

- **Billing & programs** sensors — balance, amount due, statements, lifetime totals, Auto Pay, Paperless and program enrollment (Peak Time Rebates, Green Future, Time of Day, and more), and PGE's open-cycle estimates.

![Billing and programs — balance, amount due, current bill, program enrollments, lifetime totals](./assets/readme/billing-programs.svg)

- **Bill PDFs (opt-in)** — download statement PDFs, keep them in the Home Assistant config folder, and open them from the panel with an admin login.

- **Multiple accounts** — one PGE login can hold several accounts. Add one entry per account number; setup checks that the login can see that account, and each entry gets its own device and statistics.

![Multiple accounts — one login, one independent entry per account number](./assets/readme/multi-account.svg)

- **Solar / net-metering** — signed HOURLY grid import/export split into `_consumption` / `_return` (and `_cost` / `_compensation`) for the Energy dashboard and panel.
- **Unattended login** — accounts without MFA: PGE email/password (Cognito → Apigee), stored locally with automatic token renewal; accounts with SMS verification: a device-bound refresh token, so no scheduled poll ever sends the password or triggers a text. Rate limits soft-fail instead of locking your account.
- **Resilient by default** — auth or sync failures keep your last-known sensors and recorder history; long backfills self-heal on stall; sync status always reaches a terminal state.

## How it works

A single `PGECoordinator` authenticates once per entry, then polls PGE's GraphQL endpoint on a Pacific sync clock (default **every 4 hours** from **12:00 AM** — 12am/4am/8am/noon/4pm/8pm). Closed intervals are imported as statistics; the `/pge` panel reads those same recorder statistics for its charts. Auth chain and data model details live in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) and [`docs/DATA_CONTRACT.md`](docs/DATA_CONTRACT.md).

PGE publishes usage **once overnight**, so a "stuck" latest interval near `01:00` Pacific during the day is expected — not a sync failure.

### Connection architecture

```mermaid
sequenceDiagram
    participant U as User / HA
    participant C as Cognito
    participant A as Apigee<br/>(token exchange)
    participant G as GraphQL API<br/>(resolved PGE host)

    U->>C: sign-in form: USER_SRP_AUTH and password proof
    opt SMS verification requested
        C-->>U: SMS challenge
        U->>C: User-entered code
        C-->>U: ID and refresh tokens + new device
        U->>C: ConfirmDevice using Cognito access token
    end
    U->>A: ID token
    A-->>U: Bearer token

    loop Each poll (Pacific sync clock, default every 4h)
        alt No MFA (password stored)
            U->>C: USER_PASSWORD_AUTH
            Note over U,C: REFRESH_TOKEN_AUTH only when Cognito refuses the password
        else SMS account (device-bound), when the token is due
            U->>C: REFRESH_TOKEN_AUTH with device key
        end
        C-->>U: New ID token
        U->>A: ID token
        A-->>U: New bearer token
        U->>G: Bearer + headers
        G-->>U: Usage and billing
    end

    Note over U,G: SMS challenge on a background login → stop, sign in again<br/>CAPTCHA → fail closed<br/>Refresh token rejected → sign in again<br/>Rate limit → soft-fail with cooldown<br/>401 → force renew once, then fail
```

### Data extraction pipeline

```mermaid
flowchart LR
    subgraph PGE["PGE Portal API"]
        direction TB
        GH["GetUsageCompare<br/>(HOURLY / DAILY / MONTHLY)"]
        AI["getAccountInfo<br/>(account discovery at login)"]
        BD["getAccountDetailList<br/>(balance, bills, payment history)"]
        ET["getEnergyTrackerData<br/>(open-cycle estimates)"]
        PR["getProgramsEnrollmentStatusDetails<br/>+ 6 program detail ops<br/>(PTR, TOD, battery, etc.)"]
        NM["getNetMeteringDetails<br/>(solar credits)"]
        TS["getAccountDetails<br/>(PGE TOD vs Basic summary)"]
    end

    subgraph INT["Integration"]
        direction TB
        COORD["PGECoordinator<br/>(polls on the Pacific sync clock,<br/>default every 4h)"]
        USAGE["PGEApiClient<br/>(usage API)"]
        BILL["PGEBillingApiClient<br/>(billing/programs API)"]
        AUTH["PGEAuthManager<br/>(Cognito → Apigee)"]
        BACK["backfill.py<br/>(hourly → daily → monthly)"]
        DIR["usage_direction.py<br/>(split signed import/export)"]
    end

    subgraph HA["Home Assistant"]
        direction TB
        REC["Recorder<br/>(statistics DB)"]
        ENT["sensor.pge_* entities"]
        BIN["binary_sensor.pge_*"]
        DASH["Energy Dashboard"]
        PANEL["/pge panel"]
        WEB["WebSocket API"]
    end

    AI --> AUTH
    GH --> USAGE
    BD --> BILL
    ET --> BILL
    PR --> BILL
    NM --> BILL
    TS --> BILL

    AUTH --> USAGE
    AUTH --> BILL

    USAGE --> COORD
    BILL --> COORD

    COORD --> BACK
    COORD --> DIR

    BACK --> REC
    DIR --> REC
    COORD --> ENT
    BILL --> BIN

    REC --> DASH
    REC --> PANEL
    WEB --> PANEL
    ENT --> PANEL
```

### Complete GraphQL operations map

Every GraphQL operation this integration calls, with all extracted fields:

```mermaid
flowchart TD
    subgraph USAGE["Usage API — GetUsageCompare"]
        direction TB
        U1["<b>getUsageCompare</b><br/>params: startDate, endDate, displayMode,<br/>accountId, encryptedPersonId"]
        U1F1["isCustomerEnrolledInTOD"]
        U1F2["acctType"]
        U1F3["totalKwhUsage"]
        U1F4["totalKwhCost"]
        U1L["<b>hourlyUsageList / dailyUsageList / monthlyUsageList</b>"]
        U1LF1["intervalTime · startDate · endDate"]
        U1LF2["kwh · amount · temperature"]
        U1LF3["intervalSize · usageStatus"]
        U1LF4["similarHomesKwh · efficientSimilarHomesKwh · rank"]
        U1 --- U1F1 & U1F2 & U1F3 & U1F4
        U1 --- U1L
        U1L --- U1LF1 & U1LF2 & U1LF3 & U1LF4
    end

    subgraph ACCOUNTS["Account discovery — at each login"]
        direction TB
        A1["<b>getAccountInfo</b><br/>params: null"]
        A1F1["encryptedPersonId"]
        A1F2["accountMeta → totalAccounts · hasInactiveAccounts"]
        A1G["<b>groups</b>"]
        A1GF1["groupId · numberOfAccounts · isDefault"]
        A1GF2["defaultAccount → accountNumber · encryptedAccountNumber · encryptedPersonId"]
        A2["<b>getAccountDetailList</b> (short form)<br/>only when totalAccounts is unknown<br/>or larger than the group defaults"]
        A2F["totalCount · accounts → accountNumber · encryptedPersonId"]
        A1 --- A1F1 & A1F2 & A1G
        A1G --- A1GF1 & A1GF2
        A2 --- A2F
    end

    subgraph BILLING["Billing API — getAccountDetailList"]
        direction TB
        B1["<b>getAccountDetailList</b><br/>params: accountStatus, groupId,<br/>paging, sort, filter"]
        B1F0["totalCount"]
        B1F1["accountNumber · encryptedAccountNumber"]
        B1F2["encryptedPersonId"]
        B1B["<b>billInfo</b>"]
        B1BF1["amountDue · dueDate"]
        B1BF2["lastPaymentAmount · lastPaymentDate"]
        B1BD["<b>billDetails</b>"]
        B1BDF1["amountDue · kwh · billDate · dueDate"]
        B1BDF2["previousBalance · totalAdjustments"]
        B1BDF3["totalCurrentCharges · totalBalanceAfterBill"]
        B1BDF4["billingPeriodStartDate · billingPeriodEndDate"]
        B1BDF5["encryptedBillId"]
        B1AP["<b>autoPay</b> → isEnrolled"]
        B1PP["<b>isPaperlessBillEnrolled</b> → result"]
        B1PR["<b>premiseInfo</b> → encryptedPremiseId"]
        B1SA["saDetails → encryptedSAId · saStatus"]
        B1TMP["<b>viewBillAverageTemperature</b>"]
        B1TMF["averageTemperature · date"]
        B1TMF2["totalCost · totalKwh · temperatureSource"]
        B1 --- B1F0 & B1F1 & B1F2
        B1 --- B1B
        B1B --- B1BF1 & B1BF2
        B1B --- B1BD
        B1BD --- B1BDF1 & B1BDF2 & B1BDF3 & B1BDF4 & B1BDF5
        B1 --- B1AP & B1PP & B1PR & B1SA & B1TMP
        B1TMP --- B1TMF & B1TMF2
    end

    subgraph PAYMENTS["Payment history — getAccountDetailList"]
        direction TB
        H1["<b>getAccountDetailList</b> → <b>paymentHistory</b><br/>params: as the billing call, plus php:<br/>paging limit and offset, sortDirection DESC"]
        H1F1["accountNumber · encryptedAccountNumber"]
        H1F2["totalDetailsRecords"]
        H1D["<b>paymentHistoryDetails[]</b>"]
        H1DF1["date · amountPaid · type · amountDue · kwh"]
        H1DF2["billingPeriodStartDate · billingPeriodEndDate · encryptedBillId"]
        H1 --- H1F1 & H1F2 & H1D
        H1D --- H1DF1 & H1DF2
    end

    subgraph ESTIMATES["Open-Cycle Estimates — getEnergyTrackerData"]
        direction TB
        E1["<b>getEnergyTrackerData</b><br/>params: encryptedAccountNumber,<br/>encryptedPersonId"]
        E1F1["detailsAvailable · hasMoreThan15DaysOfData"]
        E1D["<b>details</b>"]
        E1DF["billingCycleDay · numberOfBillingDays"]
        E1DF2["billToDateAmount"]
        E1DF3["minProjectedAmount · maxProjectedAmount"]
        E1CP["<b>currentBillingPeriod</b> → totalKwh"]
        E1PP["<b>previousBillingPeriod</b> → totalKwh"]
        E1 --- E1F1
        E1 --- E1D
        E1D --- E1DF & E1DF2 & E1DF3
        E1 --- E1CP & E1PP
    end

    subgraph PROGRAMS["Program Status — getProgramsEnrollmentStatusDetails"]
        direction TB
        P1["<b>getProgramsEnrollmentStatusDetails</b><br/>params: encryptedAccountNumber,<br/>encryptedPremiseId, encryptedSaId"]
        P1ES["<b>energyShifting[]</b>"]
        P1ESF["isEligible · isEnrolled · programName"]
        P1RN["<b>renewables[]</b>"]
        P1RNF["isEligible · isEnrolled · programName"]
        P1FL["ytdFlexLoadEarnings · onBillFlexLoadEarnings"]
        P1 --- P1ES & P1RN & P1FL
        P1ES --- P1ESF
        P1RN --- P1RNF
    end

    subgraph DETAIL["Program Details — best-effort ops"]
        direction TB
        D1["<b>getPeakTimeRebateEnrollmentDetails</b><br/>encryptedAccountNumber, ptrMockServerDate"]
        D1F["enrollmentStatus · cardType · totalEarnedCredit"]
        D1S["activePTRSeason · lastPTRSeason · nextPTRSeason"]
        D1E["peakTimeEvents[] → eventDate · eventEarnedCredit"]
        D1D["seasonalDates → summer, winter → start · end"]
        D2["<b>getRenewablesEnrollmentDetails</b><br/>encryptedServiceAgreementId"]
        D2F["greenFutureProgramDetails → cardType, consumptionPercentage,<br/>isEnrolled, totalConsumption"]
        D2H["habitatSupport → isEnrolled"]
        D3["<b>getTimeOfDayEnrollmentDetails</b><br/>encryptedAccountNumber, encryptedServiceAgreementId"]
        D3F["isEnrolled · cardType · annualLookBackEarnedCredit"]
        D3C["offPeakCharges · midPeakCharges · onPeakCharges · planSavings"]
        D4["<b>getSmartThermostatEnrollmentDetails</b><br/>encryptedAccountNumber"]
        D4F["isEnrolled · cardType"]
        D5["<b>getSmartChargingEnrollmentDetails</b><br/>encryptedAccountNumber"]
        D5F["enrollmentStatus · cardType · lastSeasonEarnedCredit"]
        D5S["activeSeason → name · start · end"]
        D6["<b>getSmartBatteryDetails</b><br/>encryptedServiceAgreementId"]
        D6F["isEnrolled · cardType · currentBillCreditAmount · currentBillKwh"]
        D6Y["ytdCreditAmount · ytdKwh"]
        D6S["peakTimeSeason → seasonCategory · season · startDate · endDate"]
        D7["<b>getNetMeteringDetails</b><br/>encryptedAccountId, encryptedPremiseId"]
        D7F["application → status · submitDate · isFirstBillGenerated"]
        D7Y["monthlyBill → billedEnergyThisMonth · consumption · energySavingAccountBalance · energySavingBalance · excessGeneration"]
        D8["<b>getAccountDetails</b><br/>accountNumberList → accountNumber, encryptedPersonId"]
        D8F["timeOfDayInfo → enrollmentStatus · eligibility"]
        D8S["timeOfDaySummaryInfo → basicBillAmount · todBillAmount · deltaBasicToTodAmount<br/>numberOfCalculatedBills · totalNumberOfBills"]
        D8B["timeofDaySummaryDetails[] → billDate · basicBillAmount · todBillAmount"]
        D1 --- D1F & D1S & D1E & D1D
        D2 --- D2F & D2H
        D3 --- D3F & D3C
        D4 --- D4F
        D5 --- D5F & D5S
        D6 --- D6F & D6Y & D6S
        D7 --- D7F & D7Y
        D8 --- D8F & D8S & D8B
    end


    USAGE ~~~ ACCOUNTS
    ACCOUNTS ~~~ BILLING
    BILLING ~~~ PAYMENTS
    PAYMENTS ~~~ ESTIMATES
    ESTIMATES ~~~ PROGRAMS
    PROGRAMS ~~~ DETAIL
```

With **Enable diagnostic capture** on (Configure → Sync settings, default off), the integration also sends one schema introspection query, `PGEAlphaGridIntrospection`, per integration load.

---

## Usage

### Energy Dashboard

The Energy dashboard needs the external statistic. The lifetime sensors are a second series.

1. Settings → Dashboards → Energy → **Add consumption**.
2. Pick **`PGE <account> grid consumption`**.
   - The statistic id is `pge_energy:<account_key>_consumption`. Copy it from the `external_statistic_id` attribute on `sensor.pge_<account_number>_energy` (More info).
   - The middle segment is an opaque `account_key` hash. The account number is in the label, so search for that number ([#10](https://github.com/spencerthayer/homeassistant-pge/issues/10)).
3. Leave **Lifetime import** (`sensor.pge_<account_number>_energy`) out of Grid consumption. That sensor is the lifetime total. Backfill and repairs write only the external series.
4. Solar / net-metered accounts: add **`PGE <account> return to grid`** (`pge_energy:<account_key>_return`) for **Return to grid**. Add **`PGE <account> energy cost`** and **`PGE <account> export compensation`** when those slots are wanted.

Do **not** use for Grid consumption:

- **Lifetime import** / `sensor.pge_*_energy`
- `sensor.pge_*_hourly_energy` — latest closed hour tip only
- `sensor.pge_*_current_day_energy` — Pacific day total that resets

If the dashboard shows a huge negative kWh spike, the grid source is on the lifetime sensor. Switch it to **`PGE <account> grid consumption`**, and to **`PGE <account> return to grid`** when the account generates. Clear any stale orphaned `pge_energy:*` ids under Developer Tools → Statistics.

**If you chart a `sensor.pge_*` long-term statistic** (for example a Statistics graph card on Lifetime import): from 0.14.0, Home Assistant alone compiles it from the sensor's state, so it moves when a sync lands, not per PGE hour. Up to 0.13 the integration also wrote PGE's hourly rows there, which could make Home Assistant drop statistics ([#35](https://github.com/ascasso/homeassistant-pge/issues/35)). Those older rows stay, and leave one jump in the sum around the last hour PGE had published before the upgrade. To remove it, open Developer Tools → Statistics, find the sensor, choose **Adjust sum** at that hour, and enter the jump with the opposite sign. For PGE's per-hour history, chart the `pge_energy:*` statistic instead.

### PGE panel `/pge`

The integration registers `/pge` and (for admin users, by default) a sidebar item **PGE**. Use it for usage, cost, temperature, billing, programs, Time of Day pricing, and live sync progress:

- **At a glance** — yesterday and week (Pacific Sunday → yesterday) kWh/cost, statement cycle, usage cycle vs statement, since-statement sums, PGE estimate cards with day of cycle, amount due, and last payment. Click any KPI tile to copy its label, value, and note to the clipboard. Below the tiles, a Usage combo chart shows the last complete published 24 hours (hourly, no range toolbar).
- **Usage** — combined multi-series chart with a **kWh / Dollars** switch. For generating accounts, **grid flow** bars go above zero for import and below zero for export (Opower/HA Energy style); the money line is **import cost**, or **net interval amount** (`cost − compensation`) when export credits are present in the range — an interval estimate, not PGE's statement credit bank. Ranges end at Pacific midnight of the current day. Fast-select: **24h / 3 days / 7 days / Month / This cycle / Last cycle** (default 24h), with **More…** for `6h`/`12h`/`3mo`/`6mo`/`12mo`/YTD; a preset with no data is shown but disabled. The toolbar also has older/newer arrows that move the window by whole days, an **Hour / Day / Month** switch, and a **Custom** range (calendar icon) whose dates are Pacific time in any browser. **This cycle** is the latest statement (statement start to statement end, up to yesterday). **Last cycle** is the statement before it, with its own dates; until the integration has read those dates, it is the current statement's length counted back from its start and is marked "(approximate)". **Range accounting** uses the same signed projection, sums only exact recorder values inside the range, and shows no total when it could not read them. Below the chart, **When you use energy** shows one load-shape chart at a time, picked with its chips.
- **Analytics** — weather vs usage (daily kWh vs outdoor °F, last 12 months), weather insights, cost intelligence (monthly average rate), the kWh and temperature calendars, and **Explore more** charts.
- **Billing** — balance and amount due, the current statement, lifetime totals, the billed-vs-paid and billed-kWh charts, and the **Why this bill changed** charts; when bill PDFs are enabled and a file is stored, **View bill PDF** with the statement date.
- **Time of Day** — current E-TOU period/rate KPIs with a next-transition countdown, an enrollment badge, and the week schedule grid (Sun–Sat × 24h Pacific) highlighting the current hour. Usage is bucketed by period (energy, PGE usage estimate, share, average portal ¢/kWh). The local comparison **hero** prices each imported hour of the window twice with the rates bundled with this version, once at the Time of Day rate and once at the Basic rate. When the account is not enrolled it says what Time of Day would save or cost more; when it is enrolled, whether Time of Day is saving or costing more than Basic. Neither figure is a bill. When PGE has its own Time of Day vs Basic comparison (fork issue 214), a **PGE TOD vs Basic savings** card above the hero states it in words, for example "Time of Day saved $X vs Basic over N bills" or "Basic would have cost $X less over N bills". That is PGE's figure over the bills it compared, not the selected window, so the local estimate is not reconciled with it. Until PGE has a comparison (it asks for a full month and a first Time of Day bill), no card shows. The window is chosen **in the Time of Day section** (24h / 3 days / 7 days / Month / This cycle / Last cycle / More… / custom; default Last cycle; independent of the Usage chart range). The hourly analysis covers at most 60 days: longer presets are disabled and a longer custom range is cut to its newest 60 days. A collapsed **How this was calculated** table shows the TOD and Basic lines with the rate-card ¢. A collapsed **Rates used** list shows each bundled rate row: effective date, off-, mid- and on-peak ¢/kWh, the Basic ¢/kWh in effect that day, and the PGE source. Rates ship with integration releases; if PGE changes prices before an update, set them under Configure → **Sync settings**. Holiday/off-peak days for the current year are listed in a collapsed note.
- **Programs** — each PGE program as Enrolled, Eligible, or Not enrolled, the next Peak Time Rebate event date when PGE reports one, and a Peak Time Rebate window entered with `pge_energy.set_ptr_event` (scheduled or active).
- **Sync and diagnostics** — the sync pill at the right of the tab row. Hovering it (or tapping it on a touch screen) shows a summary of the last sync; clicking it (or **Open diagnostics** in that summary) opens the **Sync and diagnostics** drawer with import progress, PGE publication gaps, Diagnostics, and **Refresh** and **Backfill** (the last 30 days) buttons.
- Configure → **Panel** customizes the sidebar link (show/hide, title, icon), the admin gate, and the default landing section (default **At a glance**, the Overview tab; a `#tab` in the URL wins). Hiding the link does **not** unregister `/pge` — it stays reachable by URL. Turning off the admin gate lets non-admins open `/pge`, but the panel's account and sync data stay admin-only, so a non-admin sees no data.

## Panel

`/pge` opens on a sticky tab row: the account when more than one is configured, six icon tabs (Overview, Usage, Analytics, Billing, Time of Day, Programs), and a sync pill that shows a summary of the last sync and opens the Sync and diagnostics drawer. The range bar sits in the Usage chart card. Overview shows the At a glance tiles in groups (Yesterday, This week, Statement, Since statement, Account), then plots the last complete published 24 hours with no range toolbar. Time of Day keeps its own range picker with the same primary chips as Usage, on one row with the calendar and More… controls.

## Panel charts

Every usage, cost and temperature chart on `/pge` ends at published data (Pacific yesterday). Billing series run later: the ledger charts through the current month, and program savings and balance through today. Gallery charts do not follow the Usage range chip. A chart with fewer than two finite points is omitted. Portal `_cost` is the PGE usage estimate. Catalog prices are the local TOD imported-energy estimate.

#### Usage combo

- Where: `#chart-usage` in Usage, and `#chart-overview-usage` on Overview.
- Represents: Grid import above zero, grid export below zero, the PGE usage estimate, and outdoor °F.
- Data: `consumption`, `return`, `cost`, `compensation`, and `temperature` through `fetchStatisticSeries` and `projectDirectionalUsage`. The money line is `cost`, or `cost` minus `compensation` when that range has a positive compensation credit.
- Window: In Usage, the selected Usage range, ending at `publishedDataEnd`. On Overview, the last 24 published hours, in kWh, with no range toolbar.

#### Weather vs usage

- Where: `#scatter` in Analytics.
- Represents: One point per closed day: daily kWh against that day's mean outdoor °F.
- Data: Daily `consumption` values and `temperature` means. Days need both samples and kWh above 0.
- Window: The `12mo` preset (the last 365 published days). Independent of the Usage range chip. Hidden with fewer than five days.

#### Monthly average rate

- Where: `#cost-per-kwh` in Analytics.
- Represents: Portal dollars per kWh by month.
- Data: Daily `consumption` and `cost`, summed by Pacific month.
- Window: The `12mo` preset. Independent of the Usage range chip.

Ledger dollars in Billing is the billed-versus-paid chart. Cost intelligence keeps the monthly average rate.

#### kWh calendar

- Where: `#heatmap-kwh` in Analytics.
- Represents: One cell per day of imported kWh. A gray cell is a day with no imported sample.
- Data: Daily `consumption`. A window of 400 days or more (All years) draws each year as its own row inside this one chart.
- Window: The chips above the calendars: 12 months (default), the two latest years, and All years; older years are in a **More years…** menu. Every year with stored consumption history is offered. Always through published end. Independent of the Usage range chip. No downsampling. Fewer than seven days show a message instead.

#### Temperature calendar

- Where: `#heatmap-temp` in Analytics.
- Represents: One cell per day of mean outdoor °F. A gray cell is a day with no temperature sample.
- Data: Daily `temperature` means. A window of 400 days or more (All years) draws each year as its own row inside this one chart.
- Window: The same chips as the kWh calendar. Always through published end. Independent of the Usage range chip. No downsampling.

#### Ledger dollars

- Where: `#ledger-bill` inside Billing.
- Represents: Billed amount and payments.
- Data: `bill_amount` and `payment_amount`, `period: "month"`.
- Window: 12 whole Pacific calendar months, ending with the current month.

#### Ledger kWh

- Where: `#ledger-kwh` inside Billing.
- Represents: Billed kWh.
- Data: `bill_kwh`, `period: "month"`.
- Window: 12 whole Pacific calendar months, ending with the current month.

#### Glance sparklines

- Where: The Yesterday and This week import and cost tiles in `#kpis`.
- Represents: A short recent trend beside the glance numbers.
- Data: Daily `consumption` and `cost`. SVG, not ECharts.
- Window: The last 30 closed Pacific days on the Yesterday tiles, the days of the current week on the This week tiles.

#### Week schedule

- Where: `#tod` `.tod-grid`.
- Represents: Pacific weekday by hour, colored off-peak, mid-peak, and on-peak. This is the schedule, not measured usage.
- Data: `todPeriodForPacific`. No recorder series.
- Window: The current Pacific week grid.

#### Period share bar

- Where: `#tod` `.tod-share-bar`.
- Represents: Share of imported kWh in off-peak, mid-peak, and on-peak.
- Data: Hourly `consumption` classified by `todPeriodForPacific`.
- Window: The Time of Day range, cut to its newest 60 days when longer.

#### Typical day

- Where: Usage, **When you use energy** chapter (always shown), `#chart-typical-day`.
- Represents: Weekday and weekend mean kWh by Pacific hour.
- Data: `typicalDayProfiles` on hourly `consumption`.
- Window: Last 28 published days. Hidden with fewer than two finite points.

#### Hour by weekday heatmap

- Where: Usage, **When you use energy** chapter, chip **Weekly rhythm**, `#chart-hour-weekday`.
- Represents: Mean kWh on a Sunday-first grid of weekday by hour.
- Data: `hourWeekdayMatrix` on hourly `consumption`.
- Window: Last 28 published days. Hidden with fewer than two finite points.

#### Monthly ridgelines

- Where: Analytics, **Explore more**, `#chart-ridgelines`.
- Represents: Mean hourly shape for each Pacific month, drawn as separate ridges.
- Data: `monthRidges` on hourly `consumption`.
- Window: Last 12 published months. A month with no hourly samples is omitted.

#### 24-hour polar clock

- Where: Analytics, **Explore more**, `#chart-polar`.
- Represents: Weekday mean kWh by Pacific hour.
- Data: `typicalDayProfiles` on hourly `consumption`.
- Window: Last 28 published days. Hidden with fewer than two finite points.

#### Daily kWh histogram

- Where: Usage, **When you use energy** chapter, chip **How big is a normal day?**, `#chart-histogram`.
- Represents: How many closed days fall in each daily kWh bin.
- Data: `histogramBins` on daily `consumption`.
- Window: Last 5 published years. Hidden with fewer than two finite points.

#### Year over year

- Where: Usage, **When you use energy** chapter, chip **This year vs past years**, `#chart-yoy`.
- Represents: Daily kWh summed by month, one series per year present.
- Data: `monthlyByYear` on daily `consumption`. A month counts only when every one of its days is present.
- Window: Last 5 published years. Hidden with fewer than two finite points.

#### Billing-cycle race

- Where: Usage, **When you use energy** chapter, chip **This bill vs last bill**, `#chart-cycle-race`.
- Represents: Cumulative imported kWh by day of the statement: the open cycle since the last statement ended, against that whole last statement.
- Data: `cycleCumulative` on daily `consumption`. Bounds come from `current_bill_start` and `current_bill_end`.
- Window: Last statement start through `publishedDataEnd`. Hidden when bounds are missing, when the statement ends at or after `publishedDataEnd`, or when fewer than two points remain.

#### Baseload band

- Where: Analytics, **Explore more**, `#chart-baseload`.
- Represents: Weekday hourly mean, with a line at the minimum of Pacific hours 0 through 5.
- Data: `typicalDayProfiles` and `baseloadFloor` on hourly `consumption`.
- Window: Last 28 published days. Hidden with fewer than two finite points.

#### Daily spread band

- Where: Usage, **When you use energy** chapter, chip **Unusual days**, `#chart-spread`.
- Represents: Daily kWh, the mean, and the mean plus or minus two sample standard deviations.
- Data: `spreadBand` on daily `consumption`.
- Window: Last 5 published years. Hidden with fewer than two finite points.

#### Published week

- Where: Analytics, **Explore more**, `#chart-published-week`.
- Represents: Hourly kWh for the latest fully closed Pacific Sunday-through-Saturday week.
- Data: `publishedWeekDays` on hourly `consumption`.
- Window: That closed week, ending before `publishedDataEnd`. Hidden when any hour of the week is missing. The second 01:00 hour of the fall-back day is optional, because PGE sends that hour once.

#### Day fingerprint

- Where: Analytics, **Explore more**, `#chart-fingerprint`.
- Represents: Each closed day as kWh, peak hour, mean °F, on-peak share, and portal cents per kWh.
- Data: `dayFingerprints` on hourly `consumption`, `cost`, and `temperature`. Days without temperature are skipped.
- Window: Last 28 published days. Hidden with fewer than two finite points.

#### Duck curve

- Where: Usage, **When you use energy** chapter, chips **Solar export** (`#chart-duck`) and **Solar by month** (`#chart-duck-months`).
- Represents: Import and export by hour, and by month the import, export, PGE usage estimate, and export compensation.
- Data: `duckHourProfiles` and `duckMonthBars` on hourly `consumption`, `return`, `cost`, and `compensation`; the month bars sum the hours by Pacific month.
- Window: Last 28 published days for the hour profile, last 12 published months for the month bars. Hidden unless `hasExport` is true.

#### Stacked area

- Where: Time of Day, **Your Time of Day** chapter, `#chart-tod-stacked`.
- Represents: Hourly imported kWh stacked by off-peak, mid-peak, and on-peak.
- Data: Hourly `consumption` classified with `todPeriodForPacific`.
- Window: Last 28 published days. Hidden with fewer than two finite points.

#### Monthly period mix

- Where: Time of Day, **Your Time of Day** chapter, `#chart-period-mix`.
- Represents: Each Pacific month as a 100% stack of the three periods.
- Data: `periodMixByMonth` on hourly `consumption`.
- Window: Last 12 published months. Hidden with fewer than two finite points.

#### Money-hours Pareto

- Where: Time of Day, **Your Time of Day** chapter, `#chart-money-pareto`.
- Represents: The hours that contribute the most local TOD imported-energy estimate, at most eight.
- Data: `moneyHourPareto` on hourly `consumption` times the catalog rate from `estimatePlanCostSeries`.
- Window: Last 28 published days. Hidden when catalog coverage is incomplete or fewer than two points remain.

#### kWh by period

- Where: Time of Day, **Your Time of Day** chapter, `#chart-period-box`.
- Represents: The spread of hourly kWh inside off-peak, mid-peak, and on-peak.
- Data: `periodBox` on hourly `consumption`.
- Window: Last 28 published days. Hidden with fewer than two finite points.

#### Local Basic minus local TOD

- Where: Time of Day, **Your Time of Day** chapter, `#chart-tod-delta`.
- Represents: Monthly local Basic minus monthly local TOD. Positive means the local TOD estimate is lower.
- Data: `todMinusBasicByMonth` from `estimatePlanCostSeries`. Portal hourly amount is not used.
- Window: Last 12 published months. Hidden when catalog coverage is incomplete.

#### Forward 48-hour ribbon

- Where: Time of Day, **Your Time of Day** chapter, `#chart-forward-ribbon`.
- Represents: The next 48 Pacific hours of the offline schedule, starting at the current hour. Bar height is the historical mean kWh for that weekday and hour. No recorder point is plotted after `publishedDataEnd`.
- Data: `forwardRibbon` using `todPeriodForPacific` and hourly `consumption` means.
- Window: Schedule for the next 48 hours. History is the last 28 published days. Hidden with fewer than two finite points.

#### Sankey

- Where: Time of Day, **Your Time of Day** chapter, `#chart-sankey`.
- Represents: Period kWh flowing into the local TOD imported-energy estimate. Link width is kWh. The target label includes the dollar total.
- Data: `sankeyFlows` from hourly `consumption` and `estimatePlanCostSeries`. A period with 0 kWh is dropped.
- Window: Last 12 published months. Hidden when catalog coverage is incomplete.

#### Degree days vs kWh

- Where: `#insights-weather`, `#chart-degree-days`.
- Represents: Daily imported kWh beside heating and cooling degree days at a 65 °F base.
- Data: `degreeDayPoint` on daily `temperature` means and daily `consumption`.
- Window: Last 5 published years. Hidden with fewer than two finite points.

#### Temperature bins

- Where: `#insights-weather`, `#chart-temp-bins`.
- Represents: Mean daily kWh in outdoor temperature bands: under 40, then each 10 °F band through 80 and above.
- Data: `tempBins` on daily `consumption` and `temperature` means.
- Window: Last 5 published years. Hidden with fewer than two finite points.

#### Statement vs portal estimate

- Where: Billing, **Why this bill changed** chapter, `#chart-statement-portal`.
- Represents: Billed amount against the summed PGE usage estimate. The window is approximate.
- Data: `statementWindows` and `statementGap` on `bill_amount` and hourly `cost`.
- Window: Statement rows present in `bill_amount`. Hidden with fewer than two finite points.

#### Bill kWh vs imported kWh

- Where: Billing, **Why this bill changed** chapter, `#chart-bill-imported`.
- Represents: Billed kWh against summed imported kWh over the same approximate statement windows.
- Data: `statementWindows` and `billVsImported` on `bill_kwh` and hourly `consumption`.
- Window: Statement rows present in `bill_amount`. Hidden with fewer than two finite points.

#### Program savings

- Where: Analytics, **Explore more**, `#chart-program-savings`.
- Represents: Year-to-date program savings. This is a mean series, not a cumulative sum.
- Data: `ytd_program_savings` means.
- Window: Last 5 years of the mean series, through today. Hidden with fewer than two finite points.

#### Balance and amount due

- Where: Billing, **Why this bill changed** chapter, `#chart-balance-due`.
- Represents: Account balance and amount due. These are mean series, not cumulative sums. Today the two lines are equal, because the balance series records the amount due.
- Data: `account_balance` and `amount_due` means.
- Window: Last 5 years of the mean series, through today. Hidden with fewer than two finite points.

#### Why this bill changed

- Where: Billing, **Why this bill changed** chapter, first chart, `#chart-bill-explainer`.
- Represents: How much of the change between the last two bills came from days in the cycle, weather, rate, and usage. The bars sum to the change in amount due.
- Data: `billExplainer` and `weatherModel` on the last two approximate statement windows, daily `consumption`, daily `temperature` means, and `bill_amount`. The model is fit on the trailing 365 days.
- Window: Statement rows present in `bill_amount`. Hidden when the model is null or fewer than two windows have daily temperature.

#### Weather-normalized counterfactual

- Where: `#insights-weather`, `#chart-weather-counterfactual`.
- Represents: Actual daily kWh against a weather model fit on an earlier baseline, plus the cumulative kWh gap. The fit is not the days drawn.
- Data: `counterfactual` and `weatherModel` on daily `consumption` and `temperature` means.
- Window: Last 5 published years. Hidden when the baseline is under 300 days, the later window is under 30 days, or the model is null.

#### Always-on load history

- Where: Usage, **When you use energy** chapter, chip **Always-on power**, `#chart-baseload-history`. It loads when that chip is picked.
- Represents: The overnight minimum (Pacific hours 0 through 5) and the steps where that floor changed. Yearly dollars use the trailing 365-day PGE usage estimate.
- Data: `overnightFloorDays` and `baseloadSteps` on hourly `consumption`, and `centsPerKwh` on trailing daily `cost` and `consumption`.
- Window: Hourly history from 2019-01-01 through `publishedDataEnd`. Hidden when no night is complete or fewer than two points remain.

#### Load-shift simulator

- Where: Time of Day, **Your Time of Day** chapter, first chart, `#chart-shift-sim`, with preset, kW, hours, and runs-per-month inputs.
- Represents: What a weekday load costs per month at each start hour. Local TOD imported-energy estimate versus Schedule 7 base plus Schedule 125. That comparison line is not a full Basic bill. Weekends are all off-peak.
- Data: `shiftCostByStartHour` using the catalog row `estimatePlanCostSeries` would use at `publishedDataEnd`.
- Window: A single weekday rate card, not a recorder range. Hidden when the catalog does not cover `publishedDataEnd`.

#### Daypart stream

- Where: Analytics, **Explore more**, `#chart-daypart-stream`.
- Represents: How usage shifts among overnight (0-5), morning (6-11), afternoon (12-16), and evening (17-23).
- Data: `daypartDays` on hourly `consumption`.
- Window: Last 366 published days. Hidden when the weather model is null or fewer than two points remain.

#### Price of a degree

- Where: `#insights-weather`, `#kpi-degree-price`. Text, not a chart.
- Represents: What each 1 °F colder day and each 1 °F hotter day costs, in dollars per degree-day.
- Data: `degreePrice` from `weatherModel` heating and cooling slopes times trailing 365-day portal cents per kWh. Labeled as the PGE usage estimate.
- Window: The last 365 published days that have both kWh and temperature. Hidden when the model or the cents per kWh is null.

### Billing & programs

When **Import billing & programs** is on (default), the same device (`PGE <accountnum>`) gains these sensors: Account balance (today the same value as Amount due: the integration reads no separate balance field yet), Amount due, Due date, Last payment amount and date, Current bill amount, energy, and period start and end, Previous balance, Current charges, Bill period avg temperature, YTD program savings, Lifetime payments, Lifetime billed, Estimated current charges and Estimated next bill (low and high) from PGE's own open-cycle projection, and Billing cycle day and length. Diagnostic sensors add Billing last sync, Next PTR event date, and Net metering (`enrolled` once PGE bills net metering, otherwise the solar application step; PGE's monthly net-metering kWh fields as raw attributes; only fetched for an account with export or a net-metering program).

Binary sensors show enrollment in Auto Pay, Paperless bill, Peak Time Rebates, Green Future, Time of Day, Smart thermostat, Habitat Support, EV Smart Charging, and Smart Battery Pilot; each program sensor has an `is_eligible` attribute, so an eligible but not enrolled program can be told apart. **PTR event detected** turns on when PGE lists a new Peak Time Rebate event date, until `pge_energy.acknowledge_ptr_event`.

The estimate sensors are PGE's projection (`getEnergyTrackerData`) and will not tie out against sums of imported hourly intervals; they stay `unknown` until PGE reports `detailsAvailable`.

### Alerts for automations

Each alert is a `pge_energy_alert` event on the Home Assistant event bus. The same alert also shows on the account's **Alerts** event entity (`event.pge_<account_number>_alerts`), so it lands in the logbook and in history, where bus events never appear. Every alert carries `alert_type`, `entry_id`, `account_key` and `source`. The Alerts entity shows the type as `event_type` and the rest of the payload as attributes, without `entry_id`. No alert carries the account number, the login email, a token, an encrypted PGE id, or text from PGE's servers: a failure is described by a fixed `reason` category. The integration sends no notifications itself; automations decide what to do with the alerts.

| `alert_type` | Sent when | Payload besides `entry_id`, `account_key`, `source` |
| --- | --- | --- |
| `auth_failed` | The integration asks for new credentials: PGE rejected the stored password (polls go on with the refresh credential), a poll failed with an authentication error (a rejected refresh token included), or PGE asked a background login for a verification code. At once, then not again until `auth_recovered`. `source: login` | `reason` (`password_rejected`, `auth` or `mfa_unsupported`), `since` |
| `auth_recovered` | A poll's login works again, with PGE no longer rejecting the stored password or asking for a code, after `auth_failed` was sent. It is sent only once PGE accepted a usage request in that poll, not when a login merely returned a token. `source: login` | `since` (start of the failure run) |
| `sync_failed` | The third usage poll in a row failed. Once per failure run. `source: poll` | `reason`, `failed_polls`, `since` (first failed poll), `last_success` (last clean poll) |
| `sync_recovered` | A poll that ran returns normally after `sync_failed` was sent; a poll with some failed days counts. `source: poll` | `since`, `failed_polls` |
| `billing_sync_failed` | The third billing sync in a row failed. Once per failure run. `source: billing` | `reason`, `failed_syncs`, `since`, `last_success` |
| `billing_sync_recovered` | A billing sync succeeds after `billing_sync_failed` was sent. `source: billing` | `since`, `failed_syncs` |
| `new_bill` | PGE shows a newer bill than the last one seen, dated no more than 7 days ago. `source: billing` | `bill_date`, `period_start`, `period_end`, `amount`, `kwh`, `due_date` |
| `amount_due_changed` | The amount due (to the cent) or the due date changed. `source: billing` | `amount_due`, `previous_amount_due`, `due_date`, `previous_due_date`, `cause` (`new_bill`, `payment` or `other`) |
| `autopay_changed` | Auto Pay enrollment flipped. `source: billing` | `enrolled`, `previous` |
| `program_enrollment_changed` | A program's enrollment flipped and the next billing sync showed the same. One alert per program. `source: billing` | `program` (`peak_time_rebates`, `time_of_day`, `green_future`, `smart_thermostat`, `habitat_support`, `smart_charging` or `smart_battery`), `enrolled`, `previous` |
| `ptr_event_detected` | PGE lists a new Peak Time Rebate event date. `source: graphql` | `event_date`, `event_earned_credit` |
| `ptr_event_starting`, `ptr_event_active`, `ptr_event_ended` | 15 minutes before, at the start of, and at the end of a Peak Time Rebate window set by hand, each once per window. `source: manual` | `label`, `start`, `end` |

Rules:

- **Nothing that is already there is announced.** The first billing sync after installing, or after upgrading from a version without these alerts, records the current bill, amount due, Auto Pay and program enrollment as the baseline and sends nothing. Turning **Import billing & programs** off forgets that baseline, so turning it back on starts from a new one instead of sending months of changes at once.
- **Thresholds.** `sync_failed` comes with the third failed usage poll in a row and `billing_sync_failed` with the third failed billing sync in a row, so a single failed poll sends nothing. At the default 4-hour polling that is 8 hours after the first failed poll; a manual refresh counts as a poll. `auth_failed` comes at once, together with Home Assistant's own reauthentication prompt. One authentication outage can send both `auth_failed` and, at the third poll, `sync_failed` with `reason: auth`; filter on `reason` to keep one.
- **Recovery.** `auth_recovered`, `sync_recovered` and `billing_sync_recovered` come only after their failure alert was sent, so an automation can dismiss the notification it raised.
- **Each alert once.** The integration saves the alert state before it sends an alert, so a restart or reload does not repeat one. A reload also takes back a change that was noted but not sent yet, and the next sync sends it. Two rare cases remain: a crash between that save and the send loses the alert, and when the storage write stalls the alert is sent while the write is still queued, so a restart before the write lands sends it again.
- **Billing alerts need billing import.** `new_bill`, `amount_due_changed`, `autopay_changed`, `program_enrollment_changed`, `ptr_event_detected` and the billing sync alerts come only with **Import billing & programs** on. Program alerts also need the premise and service ids PGE returns with the account.
- **`new_bill`.** Bills are compared by bill date, or by period end when PGE leaves the bill date out. A bill first seen more than 7 days after its date (for example after Home Assistant was off for a week) is recorded without an alert; `amount_due_changed` still says `cause: new_bill`. A bill dated more than 2 days ahead is ignored until that date comes closer.
- **`cause`** of `amount_due_changed` is `new_bill` when the bill moved forward in the same sync, `payment` when the last payment date moved forward, and `other` otherwise.
- **Failure reasons** are `auth`, `password_rejected`, `mfa_unsupported`, `login_challenge` (a CAPTCHA), `rate_limited`, `token_rejected`, `connection`, `api`, `import` and `other`.
- **Peak Time Rebate.** PGE has no API for upcoming events, so a window is entered by hand with `pge_energy.set_ptr_event` (a start and end 1 to 8 hours apart, and an optional label). **PTR event start** and **PTR event end** show the window and **PTR event active** is on during it; these three exist even with billing import off. A window alert whose time has already passed when the window is set or Home Assistant starts is not sent.

There is no due-soon alert. A Home Assistant time trigger on the Due date sensor can do that, but until [fork issue 207](https://github.com/ascasso/homeassistant-pge/issues/207) is fixed that sensor shows the day before the real due date.

The full payload contract and the known limits are in [`docs/DATA_CONTRACT.md`](docs/DATA_CONTRACT.md#alerts-pge_energy_alert).

An automation on the bus event, for a new bill:

```yaml
triggers:
  - trigger: event
    event_type: pge_energy_alert
    event_data:
      alert_type: new_bill
actions:
  - action: persistent_notification.create
    data:
      title: New PGE bill
      message: >-
        {{ trigger.event.data.amount }} USD for {{ trigger.event.data.kwh }} kWh,
        due {{ trigger.event.data.due_date }}
```

An automation on the Alerts entity, for any failure (replace `<account_number>`):

```yaml
triggers:
  - trigger: state
    entity_id: event.pge_<account_number>_alerts
    not_from:
      - unavailable
      - unknown
    not_to:
      - unavailable
      - unknown
conditions:
  - condition: template
    value_template: >-
      {{ trigger.to_state.attributes.event_type in
         ['auth_failed', 'sync_failed', 'billing_sync_failed'] }}
actions:
  - action: persistent_notification.create
    data:
      title: PGE sync problem
      message: >-
        {{ trigger.to_state.attributes.event_type }}:
        {{ trigger.to_state.attributes.reason }}
```

The `not_from` and `not_to` lines skip the state changes of a restart or reload, which restore the last alert without sending it again.

Four entities summarize the state for conditions and dashboards; they exist whatever the options, stay available when polls fail, and are listed under [Sensors & statistics](#sensors--statistics): **Alerts**, **Sync problem**, **Reauthentication required** and **Failed days**.

On `/pge`, **Waiting for PGE** means yesterday's hours haven't all arrived. Home Assistant keeps what it has and checks again automatically. **Last checked** records a completed usage check, including partial results, not a failed login or a rate-limited attempt. **Last full success** records a complete correction window. A current failure takes priority and shows **Sync issue**. Older unresolved dates appear separately as **Historical gaps**, not a current outage.

A poll can retry one failed date older than the correction window, rotating through dates still in your hourly history range. A date stays outstanding until the import succeeds. For older history, use `pge_energy.retry_failed_ranges` or a history sync.

Two repairs (Settings, System, Repairs), both warnings:

- **PGE has not synced for three days**: `sync_failed` was sent, the failures began at least 72 hours ago, and the latest reason is not an authentication one (Home Assistant's own reauthentication repair covers those) and not a CAPTCHA. It lists what to check and goes away when a sync succeeds.
- **PGE is asking for a CAPTCHA**: the latest failed poll met a CAPTCHA, which the integration cannot answer. It appears at the first such poll and goes away when a sync succeeds or a later failure has another reason.

### Bill PDFs (opt-in)

Enable **Download bill PDFs** in Configure → Sync settings (requires billing import; default **off**). After each billing sync the integration downloads the statement PDFs that the retention setting keeps to `<config>/pge_energy/<account_key>/bills/`. The PDFs are stored and opened, not read: the bill amounts come from the GraphQL billing sensors. A file already on disk is not downloaded again. When PGE has no PDF for a statement yet, or a download fails, that statement is tried again after 12 hours, then after a wait that doubles each time up to once a week; `download_bill_pdf` with `force` tries at once. With retention **Latest**, the previous statement's file stays until the new one is downloaded.

Versions before 0.13 also parsed the PDFs. On the first start of 0.13 the integration removes the 17 entities and 18 `pge_energy:<account_key>_bill_pdf_*` statistics that parsing created, once per entry. This cannot be undone.

> A bill PDF opens only with an **admin** Home Assistant login. The folder is not under `www/`, so nothing is served at `/local/…`. **View bill PDF** in the panel opens the file through a signed link that works for 60 seconds. The `pdf_url` sensor attribute is the API path `/api/pge_energy/bill_pdf/<entry_id>/<file>`, which also needs that login. Versions up to 0.12.21 stored the PDFs under `www/pge_energy/`, reachable without login; at start the integration moves every account's files out of `www/` and deletes the old copies. A saved `/local/pge_energy/…` link stops working. See [`SECURITY.md`](SECURITY.md).

### Services

All long-running services require `entry_id`. Every service is **admin only**: a call made by a signed-in non-admin user is refused with `Unauthorized`. Automations and scripts that Home Assistant runs itself are not tied to a user and keep working. `start_date` and `end_date` of `backfill` take an ISO date (`2026-11-25`) or datetime. A value without a time zone is Pacific time, and a date-only `end_date` includes that whole Pacific day. Anything else is rejected before a job starts.

| Service                              | Purpose                                                                  |
| ------------------------------------ | ------------------------------------------------------------------------ |
| `pge_energy.refresh`                 | Force a poll (optional `entry_id`)                                       |
| `pge_energy.backfill`                | Tiered hourly → daily → monthly backfill over `start_date`–`end_date`    |
| `pge_energy.retry_failed_ranges`     | Retry outstanding dates now, including dates outside automatic retries   |
| `pge_energy.reset_import_checkpoint` | Forget usage import progress (keeps history, bill PDFs, PTR, billing)    |
| `pge_energy.download_bill_pdf`       | Download a specific statement PDF (`bill_date`; optional `force`)        |
| `pge_energy.set_ptr_event`           | Schedule a manual Peak Time Rebate window (`start_date`, `end_date`; optional `label`) |
| `pge_energy.clear_ptr_event`         | Remove the scheduled Peak Time Rebate window                             |
| `pge_energy.acknowledge_ptr_event`   | Acknowledge a detected Peak Time Rebate event (turns off PTR event detected) |

---

## Configure

Settings → Devices & Services → PGE Energy → **Configure** (from any account entry):

- **Sync settings** — polling (value + minutes/hours/days unit, default **every 4 hours**), **Sync clock** (Pacific, default **12:00 AM**), correction window (default 7 days), history mode/start, hourly history days (default 365), auto backfill (default on), **Import cost statistics** and **Include diagnostic sensors** (both default on), **Import billing & programs** (default on), **Download bill PDFs** (default off) with the PDF form (detailed or simplified) and file retention (latest by default, all imported bills, or a rolling count of 12 by default), **Time of Day rates** (optional overrides for the rates shipped with the release, in USD/kWh), backfill concurrency, **API host** (see [Troubleshooting](#troubleshooting)), and the default-off diagnostic capture below.
- **Panel** — integration-wide chrome for `/pge`: show in sidebar (default on), sidebar title (default `PGE`), icon (default `mdi:transmission-tower`), admin-only (default on), default landing section (default At a glance). Sidebar _order_ stays with Home Assistant's sidebar editor / [Browser Mod](https://github.com/thomasloven/hass-browser_mod).
- **Update credentials** — email/password, plus the SMS code if PGE texts one (the password is then not stored); the account number is read-only and statistic IDs are unchanged.
- **Manual sync** — force **Refresh now** or **Backfill missing history** (uses your Sync settings). Stays available when the sidebar link is hidden.

Details: [`docs/HA_SETTINGS_HISTORY.md`](docs/HA_SETTINGS_HISTORY.md).

### Grid import/export diagnostic capture

Generating / net-metered accounts publish signed HOURLY usage: positive kWh is grid import, negative kWh is grid export ([#5](https://github.com/spencerthayer/homeassistant-pge/issues/5)). The integration splits those into non-negative `_consumption` / `_return` (and `_cost` / `_compensation`) statistics for the Energy dashboard and `/pge` panel. An off-by-default **Enable diagnostic capture** switch remains available for follow-up GraphQL captures: it logs bounded, sanitized GraphQL usage rows on lines that start with `PGE_ALPHA_GRID_CAPTURE` and sends one schema introspection request per integration load. It never logs credentials, tokens, or identifiers, but usage times and values are still private, so turn it off once the capture is done.

---

## Sensors & statistics

Every usage series is available in **both** forms:

| Use case                                    | Pick                                                              |
| ------------------------------------------- | ----------------------------------------------------------------- |
| Entity picker, History, most Lovelace cards | `sensor.pge_<account_number>_energy` (**Lifetime import**) / `_return` (**Lifetime export**) / `_cost` (**Lifetime cost**) / `_compensation` (**Lifetime compensation**) / `_outdoor_temperature` |
| Energy dashboard / statistics graphs        | **`PGE <account> grid consumption`** / **return to grid** / **energy cost** / **export compensation** (`pge_energy:<account_key>_consumption` / `_return` / `_cost` / `_compensation` / `_temperature`; see `external_statistic_id` on the lifetime import sensor) |

| Sensor                                     | Description                                               |
| ------------------------------------------ | --------------------------------------------------------- |
| Lifetime import / export / cost / compensation | Lifetime cumulative kWh / USD; hourly history is on the `pge_energy:*` statistic. Lifetime compensation is disabled by default |
| Outdoor temperature                        | Latest °F; hourly history is on `pge_energy:<account_key>_temperature` |
| Hourly energy / return / cost / compensation | Latest closed interval values. Hourly compensation is disabled by default |
| Current day energy & cost                  | Pacific-local day totals; `last_reset` is that day's midnight |
| Yesterday energy / return / cost / compensation | Pacific-local day totals; `last_reset` is that day's midnight. Yesterday compensation is disabled by default |
| Last successful update / Data age          | Sync freshness                                            |
| Latest available interval                  | Newest PGE interval end                                   |
| Time of Day period / rate                  | Current E-TOU period (`off_peak`/`mid_peak`/`on_peak`) and its rate in USD/kWh. Attributes: `next_transition_at`, `rate_source`, `rate_effective_from`, each period's rate, and the Basic comparison rate |
| TOD vs Basic savings                       | PGE's own Time of Day vs Basic comparison in USD (`deltaBasicToTodAmount`, fork issue 214): positive means Time of Day cost less than Basic over the bills PGE compared, negative means Basic would have cost less. `unknown` until PGE has a comparison. Attributes: `basic_bill_amount`, `tod_bill_amount`, `number_of_calculated_bills`, `total_number_of_bills`, and `bills` (date, Basic and Time of Day amount, newest 12) |
| PTR event start / end, PTR event active (binary) | The manual Peak Time Rebate window; see [Alerts for automations](#alerts-for-automations) |
| Alerts (event)                             | The last alert, `event_type` plus its payload as attributes; see [Alerts for automations](#alerts-for-automations) |
| Sync problem (binary, diagnostic)          | On while `sync_failed`, `billing_sync_failed` or `auth_failed` is open. Attributes: `reasons` (`auth`, `usage_sync`, `billing_sync`), `usage_failed_polls`, `usage_failing_since`, `usage_reason`, `billing_failed_syncs`, `billing_failing_since`, `billing_reason` (the counts grow from the first failure) |
| Reauthentication required (binary, diagnostic) | On while `auth_failed` is open. Attributes: `reason`, `since`, `consecutive_auth_failures` (at most one per poll), `login_cooldown_until` |
| Failed days (diagnostic)                   | Unresolved Pacific dates, excluding yesterday while PGE is still publishing. Attributes: `dates` (the newest 31), `oldest`, `newest`; no statistics |
| Sync status / Sync progress                | Diagnostic: the state of the current or last sync and its progress |
| Sync phase / ETA / detail / last error     | Diagnostic, disabled by default                           |
| Authentication expiration / Last API error | Diagnostic, created when **Include diagnostic sensors** is on, disabled by default |

Billing sensors that have a long-term statistic (Account balance, Amount due, Last payment amount, Bill period avg temperature, YTD program savings, Lifetime payments, Lifetime billed) expose `external_statistic_id` and `entity_statistic_id` for automations and custom cards. Current bill amount exposes `external_statistic_id` (`_bill_amount`), and with bill PDFs on, it and Current bill energy carry `pdf_url`, `pdf_path` and `bill_pdf_form`. Full billing/programs sensor catalog: [`docs/DATA_CONTRACT.md`](docs/DATA_CONTRACT.md).

Time of Day and Basic rates ship with integration releases, in an effective-dated catalog: each Pacific day uses the newest row effective on that date. The integration makes no request for rates (no portlandgeneral.com page-data, no PDF download). The TOD sensors resolve each period as manual override, then the catalog row for today; `rate_source` is `override` or `catalog` (`default` only when the clock is before the first row), and the attributes `rate_effective_from` and `basic_rate_effective_from` name the row in use. The Basic comparison rate is one flat rate (Schedule 7 base plus Schedule 125): override, then catalog. If PGE changes prices before a release carries them, set them under Configure → **Sync settings** → **Time of Day rates** (`tod_rate_off_peak` / `_mid_peak` / `_on_peak` / `_basic_service`). Each period override replaces only that period on the sensors; the panel estimate uses your rates only when all four are set.

---

## Known limitations

- **SMS verification needs you once per sign-in**: setup, reauth and Update credentials ask for the code; background polls renew with the device-bound refresh token and never trigger a text. **CAPTCHA and other challenges are unsupported** by design (fail closed).
- Cognito login throttle / temporary password lockout is rate-limited with a shared per-email cooldown and soft-failed — the integration never hammers `InitiateAuth`.
- **PGE publishes once overnight.** Hourly intervals for a Pacific day appear after midnight; a stuck `Latest available interval` near `01:00` PT during the day is expected. Polling is 4-hourly on a Pacific clock grid by default.
- Hourly day responses include a +1 boundary hour at `day_end`; the integration clips to `[day_start, day_end)`.
- Full history uses daily/monthly tiers once hourly retention ends (~1 year).
- DAILY windows under ~31 days may hard-error; prefer HOURLY or ≥31-day DAILY.
- MONTHLY returns the latest ~12 billing periods per call; older history requires paging backwards.
- Grid export uses signed HOURLY rows only; DAILY/MONTHLY net totals are not split into gross import/export.
- PGE's hourly temperature records are not _always_ in sync with the energy data.
- PGE has told customers they are moving away from third-party data providers to their own in-house portal, and the Opower-backed endpoints used by the upstream `opower` integration have started returning 503 ([`tronikos/opower#210`](https://github.com/tronikos/opower/issues/210)). This integration talks to PGE's own portal API and is unaffected by that shutdown.
- A dead API host fails over from `api` to `apix`; no other host is tried. HTTP 401, 403, and 429 stay on the host that answered. PGE's API is unofficial and may change without notice.

## Troubleshooting

If PGE moves their API host, set `PGE_API_HOST` to an `https://` origin on a subdomain of `portlandgeneral.com` (for example `https://api.portlandgeneral.com`, with no port or path), or enter that origin under Configure, Sync settings, API host. `PGE_API_HOST` wins when both are set. Any other host is ignored with a warning.

Common issues, including quiet expected log warnings (caught soft-failures), `sqlite3.IntegrityError: UNIQUE constraint failed` on pre-0.7.4 installs, and the logger filters that keep Settings → System → Logs focused, are collected in [`docs/HA_TROUBLESHOOTING.md`](docs/HA_TROUBLESHOOTING.md).

## Development

The pinned Home Assistant needs Python 3.14.2 or newer, and the frontend tests need Node.js 18.19+, 20.6+, or 21+. CI sets up the environment with [uv](https://docs.astral.sh/uv/):

```bash
uv venv .venv --python 3.14
uv pip install --python .venv/bin/python -r requirements_test.txt
bash scripts/run_tests.sh
```

`scripts/run_tests.sh` also runs the mypy type check against the baseline in `pyproject.toml`. The type check of the panel's JavaScript needs network access (it fetches a pinned TypeScript with `npx`), so it runs on its own: `node scripts/check_frontend_types.mjs`. Both are explained in [`AGENTS.md`](AGENTS.md) under local checks.

Local CLI testing reuses the production `api` / `auth` / `portal_auth` modules with an opt-in `.env` (gitignored, never auto-loaded): [`docs/LIVE_TESTING.md`](docs/LIVE_TESTING.md).

Development happens on `develop`. A merge of `develop` into `stable` publishes the HACS release. The Release workflow waits until CI and Prek succeeded for that push, then publishes the manifest version as Latest. Bump that version on `develop` first, because HACS will not offer a tag that already exists.

## Security

See [`SECURITY.md`](SECURITY.md). Diagnostics redact tokens, passwords, emails, person IDs, and account numbers.

## Removal

### Before you delete: reload or reinstall?

Deleting the entry erases the PGE history it imported (see below). To fix a problem, try these first, none of which removes history:

- **Reload**: Settings → Devices & Services → PGE Energy → ⋮ → **Reload**.
- **New password**: Configure → **Update credentials**.
- **Download history again**: the `pge_energy.reset_import_checkpoint` action, then `pge_energy.backfill` or a manual sync from the panel.

### Delete the entry

Settings → Devices & Services → PGE Energy → ⋮ → **Delete**, once for each account. Deleting an entry:

- **erases that account's imported history**: every `pge_energy:<account_key>_*` statistic (consumption, return, cost, compensation, outdoor temperature, billing). Adding the same account again uses the same statistic ids, so the Energy dashboard picks it up again, but the history is downloaded again only as far back as the sync settings ask (by default hourly for 365 days, daily or monthly before that). Hourly history older than that does not come back;
- deletes that entry's saved state (`.storage/pge_energy.import_state.<entry_id>`);
- removes the `/pge` panel and the `pge_energy.*` actions, once no entry is left;
- deletes the panel settings (`.storage/pge_energy.panel`) when it was the last entry, so a new install starts with the sidebar link shown and the default title, icon and landing section.

It does **not** remove:

- **Bill PDFs** in `<config>/pge_energy/<account_key>/bills/`. Delete that folder by hand if you do not want to keep them (they hold your bills). See [`SECURITY.md`](SECURITY.md).
- **Energy dashboard sources.** Settings → Dashboards → Energy still lists the PGE statistics and reports them as missing. Remove them there, or add the account again.
- **Long-term statistics of the `sensor.pge_*` entities**, which belong to Home Assistant. Developer Tools → Statistics lists them as no longer provided and offers to delete them.
- **Your automations** that use PGE entities, actions or the `pge_energy_alert` event.

### Remove the integration's files

After the last entry is deleted, remove the integration in Settings → **Marketplace** (open _Portland General Electric Energy Usage_ and remove it there), or delete `custom_components/pge_energy` for a manual install. Then restart Home Assistant.

### Stop the integration's access to PGE

Change your PGE password, then delete the entries. Older Home Assistant backups still hold the old password and refresh token: see [`SECURITY.md`](SECURITY.md#credential-revocation).

## License

[MIT](LICENSE)
