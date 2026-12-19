# Payments Service

## Overview

payments-service is the only service that talks to the external payment
provider. checkout-service calls it synchronously for every order, so
slowness or failures here show up directly in checkout as well as in
payments-service's own metrics.

## Dependencies

- the external payment provider (outbound HTTPS, outside this stack)
- the connection and credential configuration used to reach the provider

## Normal operating range

- error rate: under 2%
- p50 latency: about 110ms, occasionally higher after a provider-side
  incident, which is outside our control
- request volume: 30-70 requests per tick under normal simulated load

## Triage approach

1. Check the service's current status and recent error rate, latency and
   request volume, and note when each one changed.
2. Read recent error logs. Note whether requests fail quickly or after a
   long wait, and whether failures hit all traffic or only part of it.
3. Compare the timing of the change with the deploy history and with any
   provider-side event you can see evidence of.
4. Remember that checkout-service waits on this service, so symptoms seen
   in checkout can start here. Compare the order in which each service's
   signals changed.
5. Prefer an explanation that fits the timing, the messages and the
   metrics together over one that fits only one of them.

## Payment failures

Failed payments can come from several places: a problem on the payment
provider's side, which may be an outage or an intermittent one, a
credential or configuration problem in how this service reaches the
provider, or a change in this service's own behaviour. Each leaves
different evidence in the error messages, in how failures are spread
across traffic and across time, and in the deploy history, so look at
those before settling on one.

## Escalation

If the evidence points to the payment provider rather than to this
service, the provider's status page and support channel are the next
step. Otherwise escalate to the payments on-call owner.
