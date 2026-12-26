FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir .
RUN mkdir -p /app/data
ENV GARMIN_DATA_DIR=/app/data
CMD ["garmin-mcp"]
