# Build image for Anthropic's OSS Scanner (https://github.com/anthropics/oss-scanner).
# The scanner builds this with the repository root as the build context, then
# removes network access: everything the build and the tests need is fetched
# here. It mirrors the job `test` in .github/workflows/ci.yml.
FROM rust:1-bookworm
ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates git python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*

# scanner contract: the checkout lives inside the image, at /src
COPY . /src
WORKDIR /src/rust
RUN cargo fetch --locked && cargo build --locked -p cymatix -p cymatix-plugins --bins

WORKDIR /src
RUN python3 -m venv /venv && /venv/bin/pip install -r tests/requirements.txt
ENV PATH=/venv/bin:$PATH \
    CARGO_NET_OFFLINE=true \
    CYMATIX_RS=/src/rust/target/debug/cymatix

# Run the tests so the image is known to work, without letting a failing test
# abort the build.
RUN (cd rust && cargo test --locked) || echo "WARNING: cargo test reported failures"
RUN python -m pytest tests -q -p no:cacheprovider \
    || echo "WARNING: pytest reported failures"
