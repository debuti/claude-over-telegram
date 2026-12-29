# Telegram's library, from its own source: it holds a session of the user's account, so no
# prebuilt binary of a third party. About an hour, once:
#   docker build --output app/src/main/jniLibs tdlib    (from android/)
# JsonClient.java, in app/src/main/java/org/drinkless, comes from this same commit.
FROM ubuntu:24.04 AS build
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -yq \
    default-jdk g++ git gperf make perl php-cli unzip wget && rm -rf /var/lib/apt/lists/*
WORKDIR /home
ARG COMMIT=61f2c63ee8aa0020f00d1d937b3eefb47a466767
RUN git init -q td && cd td && git fetch -q --depth 1 https://github.com/tdlib/td.git "$COMMIT" && git checkout -q FETCH_HEAD
RUN cp td/example/android/*.sh . && ./fetch-sdk.sh SDK 23.2.8568313
RUN ./build-openssl.sh SDK 23.2.8568313 openssl
ENV CMAKE_BUILD_PARALLEL_LEVEL=5
RUN nice td/example/android/build-tdlib.sh SDK 23.2.8568313 openssl c++_static JSONJava 31 "arm64-v8a x86_64"

FROM scratch
COPY --from=build /home/td/example/android/tdlib/libs /
