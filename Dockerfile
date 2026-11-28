# EDH Deck Simulator: web app + Forge rules engine in one image (amd64 and arm64).
FROM eclipse-temurin:17-jre-jammy

ARG FORGE_VERSION=2.0.16
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-pip bzip2 curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Forge (GPL-3.0, https://github.com/Card-Forge/forge) is downloaded at build time, not bundled.
RUN mkdir -p /opt/forge \
 && curl -fL "https://github.com/Card-Forge/forge/releases/download/forge-${FORGE_VERSION}/forge-installer-${FORGE_VERSION}.tar.bz2" \
    | tar xj -C /opt/forge \
 && rm -f /opt/forge/forge-gui-mobile-dev-*.jar /opt/forge/adventure-editor-*.jar /opt/forge/*.exe

WORKDIR /srv/mtgsim
COPY requirements.txt .
RUN pip3 install --no-cache-dir -r requirements.txt
COPY app ./app
COPY web ./web
COPY precons ./precons
COPY pilot ./pilot

ENV MTGSIM_DATA=/data FORGE_DIR=/opt/forge PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080
CMD ["python3", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
