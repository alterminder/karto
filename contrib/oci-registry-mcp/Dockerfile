FROM python:3.15.2-slim AS build
RUN pip install --no-cache-dir --prefix=/install fastmcp==4.2.6

FROM python:3.15.2-slim
COPY --from=build /install /usr/local
WORKDIR /app
COPY server.py /app/server.py
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
USER 10001:10001
EXPOSE 8084
ENTRYPOINT ["python", "/app/server.py"]
CMD ["--http", "--host", "0.0.0.0", "--port", "8084"]
