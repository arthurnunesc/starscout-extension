FROM rust:1.100.0-bookworm AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock openapi.json ./
COPY src ./src
RUN rustup toolchain install 1.100.1 --profile minimal \
    && cargo +1.100.1 build --release --locked

FROM debian:bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system starscout \
    && useradd --system --gid starscout --no-create-home starscout
COPY --from=build /src/target/release/starscout-api /usr/local/bin/starscout-api
USER starscout:starscout
ENV STARSCOUT_HOST=0.0.0.0 STARSCOUT_PORT=8000
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --retries=3 CMD ["/usr/local/bin/starscout-api", "healthcheck"]
CMD ["/usr/local/bin/starscout-api"]
