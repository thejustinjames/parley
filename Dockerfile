FROM python:3.12-slim
WORKDIR /app
RUN useradd --create-home --uid 10001 parley
COPY pyproject.toml README.md ./
COPY src ./src
COPY migrations ./migrations
RUN pip install --no-cache-dir ".[all]"
ENV PARLEY_MIGRATIONS_DIR=/app/migrations
# A named volume mounted here inherits this ownership when first created.
RUN mkdir -p /app/var/objects /app/config/experiments /app/config/registry \
 && chown -R parley:parley /app/var /app/config
USER parley
EXPOSE 8600
CMD ["parley", "serve", "--host", "0.0.0.0", "--port", "8600"]
