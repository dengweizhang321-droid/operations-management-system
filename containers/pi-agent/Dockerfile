# Exact base and verified Node/npm tarballs are recorded in runtime-lock.json.
# CODEX_VERSION is passed in by build_image.py from runtime-lock.json's
# codex.version, the single source of truth; neither the version check below
# nor the LABEL hardcodes the string a second or third time.
ARG PYTHON_BASE
ARG CODEX_VERSION
FROM ${PYTHON_BASE}
ARG CODEX_VERSION
COPY --chmod=0755 .pi-build/node/bin/node /usr/local/bin/node
COPY --chmod=0755 .pi-build/uv /usr/local/bin/uv
COPY .pi-build/npm /opt/npm
WORKDIR /opt/pi
COPY containers/pi-agent/office-requirements.txt containers/pi-agent/fetch_cjk.py /opt/pi/
COPY .pi-build/office /tmp/office
RUN set -eu; \
    if [ -f /tmp/office/OFL.txt ]; then \
      python3 -I -m pip install --disable-pip-version-check --no-index --find-links=/tmp/office --no-cache-dir --only-binary=:all: --require-hashes -r /opt/pi/office-requirements.txt; \
      python3 -I /opt/pi/fetch_cjk.py /usr/local/share/fonts/teruisi /tmp/office; \
    else \
      python3 -I -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: --require-hashes -r /opt/pi/office-requirements.txt; \
      python3 -I /opt/pi/fetch_cjk.py /usr/local/share/fonts/teruisi; \
    fi; \
    python3 -I -m pip check; rm -rf /tmp/office
COPY containers/pi-agent/artifact_files.py containers/pi-agent/office.py containers/pi-agent/rebuild.py containers/pi-agent/office-sample.json /opt/pi/
COPY containers/pi-agent/package.json containers/pi-agent/package-lock.json ./
COPY .pi-build/npm-assets /tmp/npm-assets
RUN set -eu; \
    if [ -f /tmp/npm-assets/package-lock.json ]; then \
      mv package-lock.json /tmp/original-lock.json; cp /tmp/npm-assets/package-lock.json .; \
      node /opt/npm/bin/npm-cli.js ci --offline --omit=dev --ignore-scripts --no-audit --no-fund; \
      mv /tmp/original-lock.json package-lock.json; \
    else \
      node /opt/npm/bin/npm-cli.js ci --registry=https://registry.npmmirror.com --omit=dev --ignore-scripts --no-audit --no-fund; \
    fi; \
    rm -rf /tmp/npm-assets /root/.npm; ln -s /opt/npm/bin/npm-cli.js /usr/local/bin/npm; chmod -R a-w /opt/npm
COPY containers/pi-agent/entrypoint.mjs containers/pi-agent/gateway-extension.mjs containers/pi-agent/native-capabilities.mjs containers/pi-agent/plan-analysis.py containers/pi-agent/file-transfer.py containers/pi-agent/terminal.py containers/pi-agent/workspace-files.py containers/pi-agent/dependency-install.py /opt/pi/
COPY containers/pi-agent/codex-host.mjs containers/pi-agent/codex-forwarder.mjs containers/pi-agent/codex-config.toml containers/pi-agent/codex-reaper.py containers/pi-agent/codex-base-instructions.md /opt/pi/
COPY backend/pi_runner/bundled_skills /opt/pi/skill-bundles
COPY --chmod=0755 .pi-build/codex/codex .pi-build/codex/codex-code-mode-host .pi-build/codex/rg /opt/codex/bin/
RUN node --check /opt/pi/entrypoint.mjs && node --check /opt/pi/gateway-extension.mjs && node --check /opt/pi/native-capabilities.mjs && node --input-type=module -e "await import('/opt/pi/native-capabilities.mjs')" && python3 -c "import ast,pathlib; ast.parse(pathlib.Path('/opt/pi/plan-analysis.py').read_text())"
RUN node --check /opt/pi/codex-host.mjs && node --check /opt/pi/codex-forwarder.mjs && python3 -I -B -m py_compile /opt/pi/codex-reaper.py
RUN python3 -I -B -m py_compile /opt/pi/office.py /opt/pi/file-transfer.py /opt/pi/artifact_files.py /opt/pi/workspace-files.py \
 && python3 -I -B -c "import docx, pptx, xlsxwriter, openpyxl, reportlab, pandas, defusedxml" \
 && python3 -I -B /opt/pi/office.py --help && python3 -I -B /opt/pi/rebuild.py --help
RUN test -n "$CODEX_VERSION" && [ "$(/opt/codex/bin/codex --version)" = "codex-cli $CODEX_VERSION" ]
RUN chmod -R a-w /opt/pi /opt/codex && mkdir -p /workspace && chown 65532:65532 /workspace
USER 65532:65532
WORKDIR /workspace
LABEL teruisi.pi.artifacts="2"
LABEL teruisi.pi.artifact-parts="1"
LABEL teruisi.pi.workspace="2"
LABEL teruisi.pi.native-capabilities="1"
LABEL teruisi.pi.local-restore="1"
LABEL teruisi.pi.codex="${CODEX_VERSION}"
ENTRYPOINT ["node", "/opt/pi/entrypoint.mjs"]
