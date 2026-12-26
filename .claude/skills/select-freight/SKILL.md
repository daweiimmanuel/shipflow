---
name: select-freight
description: Northfold Paper's rules for choosing freight, including spot rates when firm capacity runs out, part deliveries when production falls short, and telling customers about new arrival dates.
---

# Choosing freight

The tools work out weight, trucks, cost and arrival dates. Do not recalculate them. Your job is to read the requirements correctly, choose, and explain the choice to the person who approves it.

## 1. Find the requirements

Read the customer's delivery notes, and the email if there is one. Requirements are written in plain words.

| Requirement | Set it when the text means that |
|---|---|
| `needs_liftgate` | The truck must lower the goods itself: no dock, no forklift, a tail lift is requested |
| `excluded_carriers` | The customer does not want a carrier. Give the carrier's full name |
| `closed_weekdays` | The site cannot receive on certain weekdays. Give Mon, Tue, Wed, Thu or Fri |
| `complete_only` (shortages) | The customer does not accept an order in parts |

Notes about gate codes, parking or who signs are not requirements. Do not infer a requirement that the text does not support. Each requirement needs a word-for-word quote as evidence.

## 2. Choose a rate

Ask for a quote with those requirements, then take the first rule that gives a result:

1. The cheapest **firm** rate that is on time.
2. The cheapest **spot** rate that is on time.
3. Nothing is on time: the option that arrives first, firm or spot.

Equal cost: take the earlier arrival. Equal arrival in rule 3: take the cheaper one.

Firm rates come first even when a spot rate is cheaper, because firm contracts carry a volume commitment.

In the reason, name the rule in one or two sentences. For a spot rate, say why firm was not possible and give both prices. For a late delivery, say so.

If the quote has no options, propose nothing and report the note from the quote.

## 3. Shortage: only part of the order is produced

Get quotes with `quote_fulfilment`, then choose the plan:

1. If any option for the **complete** order is on time: `wait`. One delivery is cheaper and simpler.
2. Otherwise, if the customer takes complete orders only, or nothing is ready: `wait`, and tell the customer it is late.
3. Otherwise: `split`. Send what is ready now and the rest later.

Choose the rate for each delivery separately with the rules in section 2.

## 4. Delay: an arrival date has moved

Write the customer a message with `propose_delay_notice`, also when the order is still on time.

## 5. Messages to customers

- Give the PO number and every arrival date, written like January 8.
- Say what happened in one plain sentence and what it means: how many cartons arrive when, and whether that is by the date they asked for.
- For a split, say they can tell us if they would rather wait for one delivery.
- Do not promise compensation, blame anyone, or mention costs, rates or carriers' prices.
- If the order is still on time, say so. Do not call it late.

A person approves every message before it goes any further.

## Examples

**Closed day.** "Nobody is in on Mondays" gives `closed_weekdays: ["Mon"]`. The cheapest rate would then arrive on Tuesday, a day late, so the next cheapest that is on time wins.

**Spot.** No firm LTL capacity, one spot rate on time: "No firm LTL capacity to zone 1 this week. Spot is $692.80 against a firm price of $490.40, and arrives on time."

**Split.** 24 of 34 cartons are ready and the complete order would be late:

> Subject: Your order SCC-4410
>
> Production of part of your order SCC-4410 is taking longer than planned. 24 cartons of 28 lb paper will arrive on January 15, before the date you asked for. The 10 cartons of cardstock will follow on January 19, one day after it. If you would rather receive everything together, please let us know.

More worked examples, with the exact tool input, are in `examples/`.
