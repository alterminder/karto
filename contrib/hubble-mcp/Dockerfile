FROM python:3.15.2-slim AS build
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN case "$TARGETARCH" in \
      amd64) sha=78ed68bd56d244bf2691ae4ba186d78e87e6814df58573d6de6089d0e5d7ddd8 ;; \
      arm64) sha=cccecf20e204c0bcbb2635c5efc9672fea0e33a58d01f04e94324caddb572250 ;; \
      *) exit 1 ;; \
    esac \
    && curl -fsSL "https://github.com/cilium/hubble/releases/download/v1.20.4/hubble-linux-${TARGETARCH}.tar.gz" -o /tmp/hubble.tar.gz \
    && printf '%s  /tmp/hubble.tar.gz\n' "$sha" | sha256sum -c - \
    && tar -xzf /tmp/hubble.tar.gz -C /usr/local/bin hubble \
    && rm /tmp/hubble.tar.gz
RUN pip install --no-cache-dir --prefix=/install fastmcp==4.2.6

FROM python:3.15.2-slim
COPY --from=build /install /usr/local
COPY --from=build /usr/local/bin/hubble /usr/local/bin/hubble
WORKDIR /app
COPY server.py /app/server.py
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
USER 10001:10001
EXPOSE 8083
ENTRYPOINT ["python", "/app/server.py"]
CMD ["--http", "--host", "0.0.0.0", "--port", "8083"]
