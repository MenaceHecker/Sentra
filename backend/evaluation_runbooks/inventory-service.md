# Inventory Service

## Overview

inventory-service tracks stock levels and reserves inventory for orders.
checkout-service calls it synchronously when an order is placed, so slow
or failing reservations show up directly in checkout as well as in this
service's own metrics.

## Dependencies

- an inventory database
- background and reporting jobs that share that database

## Normal operating range

- error rate: under 2%
- p50 latency: about 110ms
- request volume: 30-70 requests per tick under normal simulated load

## Triage approach

1. Check the service's current status and recent error rate, latency and
   request volume, and note when each one changed.
2. Read recent error logs and look at the wording and how often each
   message repeats. Check whether the service restarted.
3. Compare the timing of the change with the deploy history, and look for
   patterns that repeat on a schedule.
4. Remember that checkout-service waits on this service, so symptoms seen
   in checkout can start here. Compare the order in which each service's
   signals changed.
5. Prefer an explanation that fits the timing, the messages and the
   metrics together over one that fits only one of them.

## Escalation

If the cause is not clear within a short time, escalate to the inventory
on-call owner.
