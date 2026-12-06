FROM python:3.12-slim
# Source commit of this image. Set by CI (container-release.yml) from git rev-parse HEAD;
# a manual build that does not pass it produces 'unknown', which /health then reports
# and the deploy gate refuses to attribute to a commit (AUD-20260913-07).
ARG GIT_SHA=unknown
ARG BUILD_TIME=unknown
WORKDIR /app

# WeasyPrint renders every PDF deliverable, and it is a binding to the
# Pango/Cairo/GObject stack rather than a pure-Python library. Without these the
# import succeeds and rendering fails at request time with
# "cannot load library 'libgobject-2.0-0'" — which is exactly what happens on a
# Windows host without the GTK3 runtime.
#
# This image previously installed only ffmpeg, so PDF generation would have
# failed here too. The code's own skip message claimed these libraries "are
# present in the project's Linux container image"; they were not. Phase 7.5
# found that and this is the fix.
#
# fonts-dejavu-core is the fallback face. Reports inline their own WOFF so the
# document is self-contained, but a missing fallback turns any unexpected glyph
# into a blank box rather than a substituted character.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        libpango-1.0-0 \
        libpangoft2-1.0-0 \
        libcairo2 \
        libgdk-pixbuf-2.0-0 \
        libffi8 \
        shared-mime-info \
        fonts-dejavu-core \
    && apt-get install -y --no-install-recommends --only-upgrade libssl3t64 openssl openssl-provider-legacy \
    && rm -rf /var/lib/apt/lists/*

# 2026-12-06: security floor for a base-image lag. python:3.12-slim still ships
# OpenSSL 3.5.9-1~deb13u1; Debian has published 3.5.10-1~deb13u1 with security
# fixes, and the line above upgrades exactly those three packages and nothing
# else. `--only-upgrade` silently skips a package that is not installed, so the
# check below fails the BUILD if any of the three is missing or older than the
# floor. Once the base image carries 3.5.10 or later, the upgrade is a no-op and
# both lines can be removed. Kept on ONE line for the same ACR Tasks reason as
# the PDF check further down.
RUN for p in libssl3t64 openssl openssl-provider-legacy; do v=$(dpkg-query -W -f '${Version}' "$p") && test -n "$v" && dpkg --compare-versions "$v" ge 3.5.10-1~deb13u1 || { echo "FAIL: $p is '$v', need >= 3.5.10-1~deb13u1"; exit 1; }; echo "$p $v OK"; done

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Fail the BUILD if the PDF engine cannot start. A container that boots happily
# and then 503s on every PDF request is the worse outcome: the failure surfaces
# to whoever asked for a deliverable rather than to whoever built the image.
#
# Kept on ONE line deliberately. ACR Tasks runs a dependency scanner over the
# Dockerfile before it builds anything, and that scanner cannot parse a
# backslash-continued `RUN python -c "..."` block — it fails the whole run with
# "unable to understand line from weasyprint import HTML; \" before Docker
# starts. The assertion below is identical to the multi-line version it
# replaces; only the formatting changed.
RUN python -c "from weasyprint import HTML; pdf = HTML(string='<html><body><h1>build check</h1></body></html>').write_pdf(); assert pdf[:5] == b'%PDF-', 'WeasyPrint did not emit a PDF'; print('PDF engine OK, %d bytes' % len(pdf))"

COPY . .

# Run as a non-root user. Nothing in the application writes outside UPLOAD_DIR
# and /tmp. The one build step after this point is the read-only check below.
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

# Fail the BUILD if the PDF text reader cannot run. The application reads an
# uploaded PDF in a child process (app/services/pdf_text_worker.py) that refuses
# to parse unless the installed pypdf accepts every limit it sets. This runs
# that script's own self-test the way the application does: same interpreter
# flags, as the runtime user, under the same address-space ceiling
# (PDF_MAX_MEMORY_MB's default). The script always exits 0 and answers on
# stdout, so the answer is what is checked. Kept on ONE line for the same ACR
# Tasks reason as the PDF check above.
RUN out="$(python -I app/services/pdf_text_worker.py --self-test '{"max_memory_mb": 1024}')"; echo "PDF text reader self-test: $out"; echo "$out" | grep -q '"status": "self_test_ok"' || { echo "FAIL: PDF text reader self-test did not pass"; exit 1; }

# PORT ALIGNMENT - read this before changing it.
#
# Three places have to agree or the container starts and App Service never
# routes to it:
#
#   1. this CMD / EXPOSE
#   2. the App Service `appCommandLine` (Configuration > Startup Command),
#      which OVERRIDES this CMD entirely when it is set
#   3. the WEBSITES_PORT app setting, which tells App Service which port to
#      probe inside the container
#
# On DEV as of 2026-08-24 they did NOT agree: appCommandLine bound gunicorn to
# :8000 while this file exposed 8080 and WEBSITES_PORT was unset. Under the
# built-in Python stack that was harmless because appCommandLine is simply the
# startup command; in a container it means the app listens on 8000 while App
# Service probes 8080, and the site never comes up.
#
# Before a container rehearsal: clear appCommandLine (so this CMD is used) and
# set WEBSITES_PORT=8080, or align all three on one port.
ENV GIT_SHA=${GIT_SHA}
ENV BUILD_TIME=${BUILD_TIME}
LABEL org.opencontainers.image.revision=${GIT_SHA}
EXPOSE 8080

# gunicorn with the uvicorn worker, matching the startup command the built-in
# stack has been running. The 600s timeout is not decorative: report generation
# renders charts and a 300k+ document, and the default 30s kills it.
CMD ["sh", "-c", "python -m gunicorn app.main:app -k uvicorn.workers.UvicornWorker --bind=0.0.0.0:${PORT:-8080} --timeout 600 --forwarded-allow-ips='*'"]
