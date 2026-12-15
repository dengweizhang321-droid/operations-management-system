# Build from the repository root. Runtime accepts only the resulting immutable image ID.
FROM python@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    libreoffice-writer libreoffice-impress libreoffice-calc fontconfig \
    python3-defusedxml python3-openpyxl python3-pil python3-pikepdf \
    && rm -rf /var/lib/apt/lists/*
COPY containers/pi-agent/fetch_cjk.py /opt/fetch_cjk.py
RUN python3 -I /opt/fetch_cjk.py /usr/local/share/fonts/teruisi && fc-cache -f
COPY containers/codex-preview/validate.py /opt/validate.py
RUN /usr/bin/python3 -I -B -c "import defusedxml,openpyxl,PIL,pikepdf" \
    && /usr/bin/python3 -I -B -m py_compile /opt/validate.py \
    && /usr/bin/libreoffice --version
ENV HOME=/tmp SAL_USE_VCLPLUGIN=svp
USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["/usr/bin/python3","-I","-B","/opt/validate.py"]
