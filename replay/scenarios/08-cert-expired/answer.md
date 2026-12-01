The `payments.demo` certificate has expired. The certificate `shop/payments-tls` stopped being valid on **2026-11-22 at 10:00 UTC**, two days ago. Any client calling `payments.demo` or `www.payments.demo` through the `shop/payments-ingress` Ingress gets that expired certificate.

```mermaid
flowchart LR
    n0["Certificate shop/payments-tls<br/>2026-11-22T10:00:00Z"]
    n1["Ingress shop/payments-ingress"]
    n0 -.->|"SECURES"| n1
```

**What's affected**
- **Certificate `shop/payments-tls`** (issuer `homelab-ca`)
  - It was valid from 2026-11-01 09:00 to 2026-11-22 10:00 UTC.
  - It was due for renewal on 2026-11-21 at 10:00 UTC, but no renewal shows up.
  - It still reports `Ready=True` ("has not expired"). That status hasn't changed since 2026-11-01, so it's out of date and wrong.
- **Ingress `shop/payments-ingress`**
  - It serves the `payments-tls` secret for `payments.demo`, so all TLS traffic for these hosts is affected:
    - `payments.demo`, covered by the Ingress and the certificate.
    - `www.payments.demo`, which is on the certificate but isn't listed as a host on this Ingress.
  - The same Ingress also serves `other.demo` using a different secret, `unrelated-tls`. I didn't check that one.

**Probably not affected**
- `other/unrelated-ingress` uses a secret that is also named `payments-tls`. Secrets only exist inside their own namespace, though, so it points to `other/payments-tls`, a different secret. It also lists no hosts. The graph correctly doesn't connect it to this certificate.

**Why it may not have renewed (not proven)**
- I couldn't find an Issuer called `homelab-ca` in `shop`. If it's really missing, cert-manager had nothing to renew from. The certificate asks for kind `Issuer`, not `ClusterIssuer`, so this is the first thing to check.

**What I couldn't check**
- The `payments-tls` Secret itself: reading Secrets is blocked, so I couldn't see the expiry on the certificate actually stored in it.
- The Ingress sends traffic to Service `payments`, which doesn't exist in `shop`. That's a separate problem that will break traffic even after the certificate is fixed.
- The firing alerts (`CheckoutHigh5xx`, and an OOMKill of `payments-9a1b` on 2026-11-15) are older than the expiry and aren't connected to the certificate in the graph. I'm treating them as separate.

**Suggested next steps:**
1. Restore the `homelab-ca` Issuer in `shop`, or point the certificate at the issuer that does exist.
2. Force a reissue with `cmctl renew payments-tls -n shop`.
3. Check the new expiry with `openssl s_client -connect payments.demo:443 -servername payments.demo | openssl x509 -noout -dates`.

I haven't changed anything; this connection is read-only. Say "fix it" if you want a fix proposal and handoff bundle.
