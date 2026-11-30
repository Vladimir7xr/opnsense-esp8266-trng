# Security Policy

This is a personal hobby project, built for my own use. It is not a
formally audited cryptographic product — please keep that in mind before
relying on it for anything critical.

## Reporting a vulnerability

If you think you've found something security-relevant, please **don't
open a public issue**. Instead, use the [Security tab](../../security/advisories/new)
of this repository and click **"Report a vulnerability"**. That keeps
the discussion private until it's fixed.

I can't promise fast response times — this is a spare-time project — but
I'll try to get back to you when I can.

## Scope

Things I'd genuinely like to hear about:

- Predictable or biased output from the entropy source
- Mistakes in the HMAC-SHA256 conditioning or key handling

Things I already know and am not claiming otherwise:

- This code has not been audited by anyone.
- It doesn't defend against physical attacks on the ESP8266 (glitching,
  decapping, etc.). That's outside the threat model.
- It's not a replacement for a professionally audited TRNG.
