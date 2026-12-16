# Postmortem: Checkout outage at Lantern Books, 3 November

*A fictional incident written for a benchmark. Every name and number is made up.*

## Background

Lantern Books is a small online bookshop. Its storefront runs as a single web application in front of a Postgres database, with a payment provider handling cards. Orders are written to the database first and then confirmed with the payment provider. A nightly job archives completed orders older than ninety days into a separate table so the main orders table stays small.

The team is four engineers. One of them is on call each week. Alerts go to a shared chat channel and to the on-call engineer's phone.

## Timeline (all times Eastern)

- **01:00** The nightly archive job starts, as it does every night.
- **01:04** A change merged the previous afternoon makes the archive job lock the whole orders table instead of locking rows in batches. The change was meant to speed the job up by archiving everything in one statement.
- **01:05 to 06:40** The job runs far longer than usual because this is the first night the archive covers the busy back-to-school season, roughly 410,000 rows. Nobody is shopping in volume overnight, so the lock goes unnoticed.
- **06:40** Morning traffic begins. Every checkout tries to insert an order and waits on the table lock. Requests time out after thirty seconds. Customers see a spinning button and then a generic error.
- **06:52** The error-rate alert fires. It had been set to page only when errors stay above 20% for ten minutes, so it fires twelve minutes after the problem started.
- **07:05** The on-call engineer, Ruth, acknowledges the page. She first suspects the payment provider, because the provider had a status-page incident the week before, and spends fifteen minutes checking it.
- **07:21** Ruth looks at the database and sees one long-running statement holding a lock on the orders table, with more than 900 sessions waiting behind it.
- **07:24** She cancels the archive statement. The lock releases. Because the job ran as one statement, the cancellation rolls back all of its work; no rows are lost or half-moved.
- **07:26** Checkouts recover. The backlog of waiting requests clears within a minute.
- **07:40** The team confirms that no orders were charged without being recorded. Requests that timed out never reached the payment step, because the order insert comes first.

## Impact

- Checkout was unavailable for **46 minutes** of morning traffic (06:40 to 07:26).
- About **1,150 checkout attempts** failed. Comparing with the same weekday the week before, the team estimates **310 orders** were lost, worth roughly **$9,800** in sales.
- No customer was charged for a failed order and no data was lost.
- Support received 64 emails and a handful of social media complaints.

## Root cause

The direct cause was the change to the archive job. Moving rows in one large statement took a lock on the whole orders table for as long as the statement ran. Earlier versions moved 5,000 rows at a time and committed after each batch, so checkout only ever waited a fraction of a second.

The change passed review and tests. The tests used a database with a few hundred orders, where the single statement finished in milliseconds, so the lock was never visible. Nobody on the review asked how long the statement would take on production-sized data.

## Contributing factors

1. **Slow alerting.** The error alert waited for ten minutes of sustained errors before paging, which added twelve minutes before anyone looked.
2. **Misdirected first guess.** The recent payment provider incident led the on-call engineer to check the wrong system first, costing about fifteen minutes. There was no runbook step to check database locks.
3. **Job timing.** The archive job could run into business hours with nothing to stop it. There was no time limit on the job.
4. **Test data size.** Tests never ran against a realistically sized table.

## What went well

- Writing the order before charging the card meant no customer paid for an order that was not recorded.
- Cancelling the statement was safe and immediate because the job ran in a single transaction.
- The team communicated on the shared channel throughout, and support had a status message for customers by 07:15.

## Action items

| # | Action | Owner | Due |
|---|---|---|---|
| 1 | Revert the archive job to batches of 5,000 rows with a commit after each batch | Ruth | Done 3 Nov |
| 2 | Give the archive job a hard stop at 05:00 and make it resume the next night | Marco | 10 Nov |
| 3 | Page when checkout errors exceed 5% for two minutes | Ruth | 7 Nov |
| 4 | Add "check for long-running locks" as the first step in the checkout runbook | Jin | 7 Nov |
| 5 | Run migration and batch-job tests against a copy of production-sized data | Marco | 1 Dec |
| 6 | Add a lock-wait timeout of five seconds on the checkout's order insert, so users get a fast, clear error | Jin | 14 Nov |

## Lessons

A change that is safe on small data can be dangerous on real data, and our tests did not tell the difference. Alerts tuned to avoid noise were tuned so loosely that they hid a real outage for twelve minutes. And when something breaks, the first thing to check should come from a runbook, not from memory of last week's incident.
