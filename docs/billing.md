# Frank Energie billing explained

This guide explains Dutch monthly invoices for dynamic electricity and gas
contracts and how to check your [annual or final settlement](#annual-or-final-settlement)
against Home Assistant.

## Dynamic monthly billing

Frank Energie bills energy in advance. The regular monthly invoice is sent around the 11th, with collection around the 18th (an alternative collection date around the 25th can be requested).

The monthly invoice combines an estimate for the upcoming month with a correction for a previous month.

1. Frank estimates next month's prices and usage. It uses expected annual consumption and the connection's MFFBAS consumption profile (formerly NEDU) to account for seasonal changes.
2. After the month ends, Frank prices actual consumption and feed-in at the rate for each interval.
3. Frank settles the difference between estimated and actual energy costs on the next monthly invoice.

### Example of the monthly cycle

An invoice received in April may include the following items.

- Fixed delivery charges, network charges and energy-tax instalments.
- Estimated consumption costs for May.
- A correction for actual consumption and prices in March, compared with the estimate already invoiced for March.

## Dynamic advance payment versus fixed advance payment

### Dynamic advance payment

- The advance payment is recalculated every month, based on expected consumption for that month and estimated market prices.
- The expected consumption reflects the consumption profile and seasonal factors such as weather.
- Frank normally charges one twelfth of the estimated annual energy tax each month.
- At the end of each month, the estimated costs are compared with the actual consumption and actual prices.
- An underestimate increases a later invoice, while an overestimate reduces it.

This means monthly payments typically rise in winter and fall in summer, reflecting seasonal consumption and price estimates rather than keeping the same payment amount all year.

### Fixed advance payment

With a fixed advance payment, the customer pays the same amount every month, regardless of the month's actual consumption or prices. The amount is estimated from expected annual consumption and prices. Summer overpayments may act as a buffer for winter consumption. The main reconciliation then takes place on the annual or final settlement.

### What is the practical difference?

With a dynamic contract, Frank corrects the variable energy costs each month.
The energy tax on your monthly invoice still reflects an estimate. Frank checks
it against actual usage on the [annual or final settlement](#annual-or-final-settlement).
With a fixed contract, both usage and energy tax are reconciled at settlement.

For example, twelve monthly tax instalments of €40 add up to €480. If the
tax on your actual usage comes to €510, the extra €30 increases the balance
on your statement, even if all monthly energy charges were correct.

## Network charges: where to find the current amount

Network charges (netbeheerkosten) pay for the energy network and the connection, and are passed on to the regional network operator. Frank Energie collects these charges through its invoice.

To find the amount currently paid each month:
1. Open the monthly invoice in the Frank Energie app or the email containing the invoice.
2. Look under **Fixed costs (Vaste kosten)** for **Network charges (Netbeheerkosten)**.
3. Use the amount in the **including VAT (incl. btw)** column to identify the current monthly charge.

Network charges differ between households, because the regional network operator and the connection capacity determine the tariff. The cited Frank Energie article also notes an expected increase of approximately 20% for 2027; the actual increase in euros depends on the household and its network operator. Treat this percentage as an indicative estimate from the supplier, not a universal tariff.

## Invoice components

### Fixed and regulated components

Monthly instalments normally include fixed supply fees, network charges and
one twelfth of the energy tax on your estimated annual usage. The separate
energy-tax reduction for eligible electricity connections depends on the
number of supply days.

### Dynamic energy components

The monthly invoice compares these amounts for electricity and gas.

- **Estimated costs** use the expected consumption and average price for the upcoming month.
- **Actual costs** use a previous month's consumption and the average price weighted by usage.
- **Previously invoiced** is the estimate already billed for that previous month.

The monthly adjustment therefore primarily concerns the actual energy consumption and its applicable dynamic prices, rather than recalculating all fixed and regulated charges each month.

### Electricity export

The invoice may also show expected and actual proceeds for exported electricity. Actual export proceeds are based on the applicable market prices and export-specific surcharges or deductions. The invoice guide explains that the market price for export is the same underlying market price as consumption, but different additions or deductions may apply.

Frank Energie now refers to the **feed-in charge (terugleverkosten)** rather than the former term **feed-in purchase fee (inkoopvergoeding teruglevering)**. When interpreting older invoices, documentation or API-derived values, treat these as the old and new names for the same feed-in cost concept; do not confuse this charge with the market-price compensation paid for exported electricity.

## Annual or final settlement

Frank issues an annual statement (*jaarafrekening*) after 12 months of supply.
If you end the contract, you receive a final statement (*eindafrekening*) instead.
Expect it within about six weeks of the end of the supply year or contract.

Find the **supply period** (*leveringsperiode*) on the first page. It can span
two calendar years. Use the same dates and connections for both sides of
the calculation.

**Settlement balance = actual costs for the supply period − instalments invoiced for that period.**

### Reading the cost breakdown

| Dutch invoice label | What to check |
| --- | --- |
| Variabele kosten elektriciteit/gas | On a dynamic contract, Frank applies the rate for each usage or feed-in interval. The total includes the sourcing fee, VAT and export proceeds. |
| Energiebelasting | Frank calculates tax on actual kWh and m³ at the rates applicable during the supply period. |
| Vermindering energiebelasting | For an eligible home or workplace, Frank prorates the annual electricity tax reduction by the number of supply days. |
| Netbeheerkosten | The regional network operator sets the tariff for your connection type. Frank collects the charge for the supply days and passes it on to the operator. |
| Vaste vergoeding | Frank converts the monthly supply fee to a daily rate and multiplies it by the number of supply days. |
| Verstuurde termijnbedragen | Frank deducts the instalments it invoiced, assuming you paid them all. Use the amount on the statement even if a direct debit failed. |

### What you pay or receive

Check **Totaal bedrag onder de streep**. A positive balance means you owe Frank
money. Frank normally collects it around the due date (*vervaldatum*).
Unpaid invoices remain due. A negative balance is a credit. Frank first
offsets outstanding invoices and normally transfers any remaining credit
within seven days. If those invoices exceed the credit, you still owe the difference.

For example, if actual costs are €1,440 and invoiced instalments total
€1,500, the statement shows **−€60**. If €25 of those instalments is still
unpaid, Frank uses €25 of the credit to clear it and transfers **€35**.
The statement alone cannot tell you which payments cleared.

Cashback and referral rewards (*vriendenbonus*) are handled separately.
Check the Frank Energie app and the terms of your offer for the amount
and payment date. Leave these rewards out of the settlement calculation.

### Checking the detailed pages

Follow Frank's illustrated [Leeswijzer afrekening](https://www.frankenergie.nl/nl/leeswijzer-afrekening)
alongside your statement.

- **Page 2** lists meter readings. A tax rate change can split the supply period. The gas correction factor (*Corr. Factor*) accounts for differences in the energy content of the gas.
- **Page 3 onwards** shows separate weighted prices for consumption and feed-in. The weighted average for electricity consumption (*gewogen gemiddelde*) includes VAT and excludes the sourcing fee. On the monthly invoice that price includes the fee and excludes VAT.
- **The last page** lists the instalments included in the calculation. If only one connection ends, Frank may include just its share of a combined invoice.

Frank calculates the first-page total before rounding individual subtotals.
Adding the displayed subtotals can therefore give a difference of a few cents.

### Comparing the statement with Home Assistant

**Costs this year** and **Costs previous year** group invoice amounts by
the calendar year in which each invoice period starts. For a July–June
statement, relevant invoices can appear in both years. Use the `Invoices`
attribute to inspect each period's `Start date` and `Total amount`.
The statement gives the final balance.

The [Insight sensors](entities.md#insight-selected-reporting-period) show
usage costs and feed-in compensation at **Marktprijs+** for the selected period. They
exclude the energy tax, network charges and fixed supply fees needed to
reconcile the whole bill.

## First billing month

If supply starts during the signup month, Frank may send an invoice for the remaining days of that month as well as the next month's regular instalment. If fewer than four supply days remain in that first month, those days are generally included in the annual or final settlement instead.

## Timing summary

| Item | Typical timing |
|---|---|
| Monthly invoice | Around the 11th |
| Collection | Around the 18th |
| Alternative collection date | Around the 25th, by request |
| Upcoming month | Estimated and billed in advance |
| Previous month | Actual costs reconciled on the following invoice |
| Annual or final statement | Within about six weeks after the supply year or contract ends |
| Additional payment | Around the due date on the statement |
| Remaining credit after offsets | Normally transferred within seven days |

These dates are typical rather than guaranteed.

## Sources

- [Frank Energie: Hoe we factureren](https://www.frankenergie.nl/nl/hoe-we-factureren)
- [Frank Energie: Hoe we factureren (dynamisch)](https://www.frankenergie.nl/nl/hoe-we-factureren-dynamisch)
- [Frank Energie: Dynamisch voorschot vs vast voorschot](https://www.frankenergie.nl/nl/kennisbank/dynamisch-energiecontract/dynamisch-voorschot)
- [Frank Energie customer service: Where to find current network charges](https://klantenservice.frankenergie.nl/hc/nl/articles/53347402404113-Waar-zie-ik-hoeveel-ik-nu-betaal-aan-netbeheerkosten)
- [Frank Energie customer service: dynamic billing system](https://klantenservice.frankenergie.nl/hc/nl/articles/52371300740497-Het-dynamische-facturatiesysteem-hoe-werkt-dat-nou-precies)
- [Frank Energie: Leeswijzer termijnfactuur](https://www.frankenergie.nl/nl/leeswijzer-termijnfactuur)
- [Frank Energie – Controle van afrekeningen](https://www.frankenergie.nl/nl/controle-van-afrekeningen)
- [Frank Energie – Hoe we factureren bij een vast contract](https://www.frankenergie.nl/nl/hoe-we-factureren-vast)
- [Frank Energie – Cashback Spelregels](https://klantenservice.frankenergie.nl/hc/nl/articles/52371335035281-Cashback-Spelregels-Frank)
- [Frank Energie – Vriendenkorting](https://klantenservice.frankenergie.nl/hc/nl/articles/52371335356177-Hoe-werkt-de-korting-als-ik-vrienden-bij-Frank-aanbreng)
- [Frank Energie customer service: annual or final settlement](https://klantenservice.frankenergie.nl/hc/nl/articles/52371779835665-Wat-is-de-jaar-of-eindafrekening)

This document summarizes the published guidance; actual invoices, contract conditions and current tariffs take precedence.
