# AgentCore runtime image: a stateless forwarder. The engine service (with SQLite) runs elsewhere.
FROM --platform=linux/arm64 python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir bedrock-agentcore==1.* httpx==0.28.1
COPY app.py .
ENV SETUHAUL_ENGINE_URL=http://engine.internal:8000
EXPOSE 8080
CMD ["python", "app.py"]
