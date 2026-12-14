# The router, with the gbrain CLI it shells out to for memory. No secrets, no data.
FROM oven/bun:1.4.2-slim AS bun

FROM python:3.12-slim
COPY --from=bun /usr/local/bin/bun /usr/local/bin/bun
# Outside the home folder, which is the mounted data.
ENV BUN_INSTALL=/opt/bun PATH=/opt/bun/bin:$PATH
RUN HOME=/tmp/build bun install -g github:garrytan/gbrain#668b9ba && chmod -R a+rX /opt/bun && rm -rf /tmp/build
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY smart_ai_router smart_ai_router
RUN pip install --no-cache-dir .
ARG VERSION=unknown
ENV SMART_ROUTER_VERSION=$VERSION PYTHONUNBUFFERED=1
EXPOSE 8001
CMD ["python", "-m", "smart_ai_router"]
