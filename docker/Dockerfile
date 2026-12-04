# Where each conversation's Claude runs when SANDBOX_DOCKER is on (the default).
# Playwright's image brings Node and browsers, so end-to-end tests run in here too.
FROM mcr.microsoft.com/playwright:v1.56.1-noble

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential ca-certificates curl gh git jq openssh-client python3 python3-pip \
        python3-venv ripgrep unzip zip ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# A whole JDK of its own (Eclipse Temurin, Adoptium's apt repo), for Gradle and Android
# builds: the host's Java, mounted, lacks javac and points at its /etc config and certs.
RUN curl -fsSL https://packages.adoptium.net/artifactory/api/gpg/key/public \
        | gpg --dearmor -o /usr/share/keyrings/adoptium.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/adoptium.gpg] https://packages.adoptium.net/artifactory/deb $(. /etc/os-release && echo "$VERSION_CODENAME") main" \
        > /etc/apt/sources.list.d/adoptium.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends temurin-21-jdk \
    && rm -rf /var/lib/apt/lists/*
ENV JAVA_HOME=/usr/lib/jvm/temurin-21-jdk-amd64

# Rust (stable, with clippy, rustfmt and the wasm and Android targets), writable by the agent so
# cargo install and rustup can add to it.
ENV RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo PATH=/usr/local/cargo/bin:$PATH
RUN curl -fsSL https://sh.rustup.rs | sh -s -- -y --no-modify-path --profile minimal \
        --default-toolchain stable --component clippy,rustfmt \
        --target wasm32-unknown-unknown,aarch64-linux-android,armv7-linux-androideabi,x86_64-linux-android,i686-linux-android \
    && chmod -R a+w "$RUSTUP_HOME" "$CARGO_HOME"

# wasm-bindgen's CLI, for Rust to the web. Its version must match the wasm-bindgen crate's:
# a project on another one installs its own with cargo install (kept in its home).
RUN v=0.2.129 && curl -fsSL "https://github.com/wasm-bindgen/wasm-bindgen/releases/download/$v/wasm-bindgen-$v-x86_64-unknown-linux-musl.tar.gz" \
        | tar xz --strip-components=1 -C /usr/local/bin \
            "wasm-bindgen-$v-x86_64-unknown-linux-musl/wasm-bindgen" \
            "wasm-bindgen-$v-x86_64-unknown-linux-musl/wasm-bindgen-test-runner" \
            "wasm-bindgen-$v-x86_64-unknown-linux-musl/wasm2es6js"

# uv, for Python projects.
RUN curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh

# Android SDK, writable by the agent so sdkmanager can add platforms, the NDK and so on.
ENV ANDROID_HOME=/opt/android-sdk
ENV PATH=$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$PATH
RUN mkdir -p "$ANDROID_HOME/cmdline-tools" && cd /tmp \
    && curl -fsSLo clt.zip https://dl.google.com/android/repository/commandlinetools-linux-13114758_latest.zip \
    && unzip -q clt.zip && mv cmdline-tools "$ANDROID_HOME/cmdline-tools/latest" && rm clt.zip \
    && yes | sdkmanager --licenses > /dev/null \
    && sdkmanager "platform-tools" "platforms;android-36" "platforms;android-37.0" \
        "build-tools;35.0.0" "build-tools;36.0.0" "build-tools;36.1.0" \
        "ndk;29.0.14206865" > /dev/null \
    && chmod -R a+w "$ANDROID_HOME"

# The host user, under the same uid and home: files keep their owner, and ssh, git and
# Claude find their settings in the mounted home paths.
ARG USER_NAME USER_ID GROUP_ID HOME_DIR
RUN old="$(getent passwd "$USER_ID" | cut -d: -f1)"; \
    if [ -n "$old" ]; then userdel -r "$old" 2>/dev/null || userdel "$old"; fi; \
    getent group "$GROUP_ID" >/dev/null || groupadd -g "$GROUP_ID" "$USER_NAME"; \
    useradd -u "$USER_ID" -g "$GROUP_ID" -d "$HOME_DIR" -m -s /bin/bash "$USER_NAME"
