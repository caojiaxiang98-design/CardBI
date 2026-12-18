FROM python:3.14-slim AS build
WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src
RUN python -m pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.14-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN groupadd --system cardbi && useradd --system --gid cardbi --home-dir /nonexistent cardbi
COPY --from=build /wheels /wheels
RUN python -m pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels \
    && mkdir -p /var/lib/cardbi/exports \
    && chown -R cardbi:cardbi /var/lib/cardbi
USER cardbi
WORKDIR /app
EXPOSE 8080
CMD ["cardbi-web"]
