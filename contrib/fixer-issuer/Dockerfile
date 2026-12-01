FROM python:3.15.2-slim
RUN pip install --no-cache-dir pyjwt==2.15.1 cryptography==50.0.2
WORKDIR /app
COPY server.py /app/server.py
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
USER 10001:10001
EXPOSE 8443
ENTRYPOINT ["python", "/app/server.py"]