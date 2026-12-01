# Proxy and replay resources only; live MCP services and signed Relate CLI are separate.
# Built from the uv lock file: the same dependencies as the tests.
# Back on the latest-stable Python: pyyaml 6.0.4 ships cp315 wheels (amd64 and
# arm64) with the libyaml C parser, about 7x faster on large pod lists. That
# ends the python:3.14.10-slim exception, which existed only because pyyaml
# 6.0.3 had no cp315 wheel and built from sdist without libyaml on 3.15.
FROM python:3.15.2-slim

# uv pinned to the latest stable release; only used to install the lock file.
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    PATH="/app/.venv/bin:$PATH"

# Install the locked dependencies before copying src/ so source edits do not
# bust the dependency layer. The BuildKit cache mount keeps uv's download cache
# out of the image layers entirely.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project

COPY README.md ./
COPY src ./src
# Mappings, fixtures and scope-check rules are wheel resources; samples are copied only into the image.
COPY mappings ./mappings
COPY fixtures ./fixtures
COPY samples ./samples
COPY examples/scoped-gateway/scope-rules.yaml ./examples/scoped-gateway/scope-rules.yaml
COPY docs/site ./docs/site
COPY proxy.yaml proxy.live.example.yaml ./
COPY compose/proxy.k8s.yaml ./compose/proxy.k8s.yaml
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev

# Bake the checksum-verified agentgateway v1.7.0 binary for TARGETARCH so
# `docker run -p 127.0.0.1:8765:8765 … karto demo --fixer` needs no download at runtime.
ARG TARGETARCH
RUN python3 -c '\
import hashlib, os, pathlib, urllib.request; \
arch = os.environ.get("TARGETARCH") or ("arm64" if os.uname().machine in ("aarch64", "arm64") else "amd64"); \
sums = { \
    "amd64": "1b2fc01a2de29ca113bbb6258b5cae7b1eb3c724071c09d687a449132f2f42f8", \
    "arm64": "85724a15dc9f5179fb6e2fd85b0ba2d4fea56dd289abb8bf8fefadc3bea8b89e", \
}; \
assert arch in sums, f"unsupported TARGETARCH: {arch}"; \
asset = f"agentgateway-linux-{arch}"; \
url = f"https://github.com/agentgateway/agentgateway/releases/download/v1.7.0/{asset}"; \
data = urllib.request.urlopen(url, timeout=120).read(); \
digest = hashlib.sha256(data).hexdigest(); \
assert digest == sums[arch], f"checksum mismatch: {digest} != {sums[arch]}"; \
out = pathlib.Path("/usr/local/bin/agentgateway"); \
out.write_bytes(data); \
out.chmod(0o755); \
print(f"Installed {asset} sha256={digest}")'
ENV AGENTGATEWAY_BINARY=/usr/local/bin/agentgateway

# The fixture stubs resolve their fixtures relative to the source tree; pin
# the directory so the installed package finds them inside the image.
ENV KARTO_FIXTURES_DIR=/app/fixtures
# The Connections store (karto.db, which holds upstream tokens) lives on the
# karto-data volume. The directory is owner-only; Docker copies that mode into
# a fresh named volume, and the proxy re-asserts 0700/0600 at startup.
# Pass KARTO_DB_KEY or KARTO_DB_KEY_FILE at runtime to encrypt stored secrets at
# rest (never bake a key into the image).
ENV KARTO_DATA_DIR=/app/data
# The viewer's Hand off panel then says its paths are container paths and
# offers the README's volume export command for the run.
ENV KARTO_IN_CONTAINER=1

RUN useradd --create-home --uid 10001 karto \
    && mkdir -p /app/evidence /app/data \
    && chown -R karto:karto /app/evidence /app/data \
    && chmod 700 /app/data
USER karto

# Inside a container the viewer must bind 0.0.0.0 to be reachable through the
# published port; the 127.0.0.1 default would only serve the container itself.
EXPOSE 8765 8000
ENTRYPOINT ["karto"]
CMD ["demo", "--viewer-host", "0.0.0.0"]