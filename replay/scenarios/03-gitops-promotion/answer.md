The last promotion deployed checkout image `7caff362…`, and Argo CD links it to commit `b291db7`, "lower checkout memory limit to 128Mi (#17)". Some of the records don't agree with each other, though, so I can't confirm that commit is all the promotion carried.

There's no Kargo Stage called `mcgp-demo`. The Stage is `mcgp/checkout`, and it promotes into the Argo CD Application `argocd/mcgp-demo`.

**What it deployed**
- **Promotion:** `checkout.01m7mfhby3khde8mrx8kabtdtc.704a163`, which succeeded. It ran from 2026-11-17 10:06:14Z to 10:10:01Z.
- **Freight:** `704a163b…` (alias `ignorant-raccoon`).
- **Image:** `registry.alter.lab/mcgp-demo/checkout:7caff362ef85cdb36b5978019f4d779474dd7dda`, digest `sha256:7792a539…c8a7`.
- **Steps:** Kargo changed the image in `applications/mcgp-demo/deployment.yaml`, pushed commit `d0bda00`, opened PR #294 in `alterminder/homelab` and waited for it to merge. Kargo recorded the merge commit as `b291db7`, then triggered an Argo CD sync of `mcgp-demo`, which synced the Deployment, Service and ServiceMonitor for `checkout`.

**The config change it's linked to**

```mermaid
flowchart LR
    n0["Stage mcgp/checkout"]
    n1["Application argocd/mcgp-demo"]
    n2["Commit alterminder/homelab@b291db7<br/>2026-11-16T20:57:00Z"]
    n0 -.->|"AUTHORIZED_FOR"| n1
    n1 -.->|"SYNCED_FROM"| n2
```

Argo CD is synced to `b291db73e00a…`. On GitHub that commit is **"mcgp-demo: lower checkout memory limit to 128Mi (#17)"**, and it changes `applications/mcgp-demo/checkout/deployment.yaml` from `memory: 256Mi` to `memory: 128Mi`. This shows the commit is linked to the promotion, not that it caused anything.

**Why I can't confirm it**
- **Timing:** the commit is dated 2026-11-16 20:57Z, about 13 hours before the promotion started. Kargo, however, records it as the merge commit of PR #294, made around 10:09Z on 11-17.
- **PR number:** the commit message says #17, not #294.
- **Different file:** the commit changes `applications/mcgp-demo/checkout/deployment.yaml`, but Kargo updated the image in `applications/mcgp-demo/deployment.yaml`. The diff GitHub returned doesn't include the image change.
- **Diff mismatch:** GitHub's stats count 2 lines added and 2 removed, but the diff shows only one of each, so the diff may be cut off.
- **Missing from GitHub:** PR #294 and the Kargo commit `d0bda00` returned "not found". The image's source commit `7caff362` isn't in `demo/shop` either. I couldn't check the actual merge chain.

**Current state**
The Stage and the Argo CD Application have both shown **Progressing** since 2026-11-17 10:10Z. The Application's image list still includes the previous tag `ffe0289d…` next to the new one. A 128Mi memory limit could plausibly be involved, but I haven't checked that.

Next I can look at the `checkout` pods in `mcgp-demo` (restarts, OOMKilled, logs) and the Deployment's actual memory limit. That would show whether the 128Mi limit is live and whether the rollout is stuck.
