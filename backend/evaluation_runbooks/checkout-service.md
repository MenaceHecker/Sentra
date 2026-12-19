# Checkout Service

## Overview

checkout-service owns the cart-to-order flow. It receives checkout
requests from the frontend, validates the cart, creates an order record,
and hands off to the services it depends on to finish the purchase. It is
the most user-facing service in the stack, so any elevated error rate or
latency here shows up quickly as failed or slow purchases.

## Dependencies

- payments-service (synchronous call, blocks the checkout response)
- inventory-service (synchronous call, blocks the checkout response)
- an external shipping-rate provider (synchronous call)
- an orders database

## Normal operating range

- error rate: under 2%
- p50 latency: about 110ms
- request volume: 30-70 requests per tick under normal simulated load

A sustained error rate above 5% should be treated as an active incident,
not noise.

## Triage approach

Start from what users see, then narrow it down with evidence:

1. Check the service's current status and recent error rate, latency and
   request volume, and note when each one changed.
2. Read recent error logs and look at the wording and how often each
   message repeats, not just that errors exist.
3. Look at the deploy history and compare deploy times with the time the
   change began. A deploy near the change is a lead, not a conclusion.
4. Because calls to other services block the response, check the same
   signals on the services this one calls before deciding where a problem
   starts.
5. Prefer an explanation that fits the timing, the messages and the
   metrics together over one that fits only one of them.

## Escalation

Checkout failures directly block revenue. If the cause is not clear
within a short time, escalate to the on-call owner of the service that
the evidence points to.
