I couldn't tie `catalog-6c7d` to a pull request. The chain stops at the commit, and I couldn't find the repository that holds that commit.

**What is linked:**
- Pod `shop/catalog-6c7d` has been running since 2026-11-15T09:42:00Z with 0 restarts.
- It runs the image `ghcr.io/demo/shop-catalog:41dabae7b9269b285d97d343465fadf2fc075403`.
- The image digest is `sha256:652f5501…b4af57`.
- The tag looks like a commit SHA, `41dabae7b9269b285d97d343465fadf2fc075403`.

```mermaid
flowchart LR
    n0["Pod shop/catalog-6c7d<br/>2026-11-15T09:42:00Z"]
    n1["ImageTag ghcr.io/demo/shop-catalog:41dabae"]
    n0 -->|"RUNS_IMAGE"| n1
```

**What's missing:**
- I guessed the GitHub repository as `demo/shop-catalog` from the image name. The commit lookup returned "repository not found", so the guess was wrong.
- There are no Freight records in the `shop` namespace.
- No past runs mention this commit.
- Without the repository, I can't fetch the commit or find a PR that contains it.

If you give me the GitHub owner and repo, I'll fetch the commit, find its PR and re-run the path.
