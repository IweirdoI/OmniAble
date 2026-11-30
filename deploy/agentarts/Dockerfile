FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY deploy/agentarts/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY src/integrations/agentarts/ ./src/integrations/agentarts/
COPY frontend/src/order-practice-sample.json ./frontend/src/order-practice-sample.json
EXPOSE 8080
USER 10001
CMD ["uvicorn", "src.integrations.agentarts.runtime:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
