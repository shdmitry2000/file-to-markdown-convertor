# Base pinned by digest, not :latest. These images go through a scan gate, so a
# rebuild of the same commit must produce the same CVE profile; with a floating
# tag it silently would not. Bumped 2026-09-16 in answer to the Xray export of
# that day: the new digest ships openssl-libs 3.5.8-1.el9_8 (RHSA-2026:67165),
# expat 2.5.0-6.el9_8.3, coreutils-single 8.32-41.el9_8.1 and glib2
# 2.68.4-19.el9_8.10, which between them close thirteen of the findings. What is
# left on the RHEL side — libxml2, pcre2, curl-minimal, util-linux, libsolv —
# Red Hat has published no fix for at any version, so no digest reaches them.
#-*--*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*#
#
#                                 |
#                                 |
#                                 |
#                                 |
#                                 |
#   This file was created by      |
#                                 |
#   Sisyphus the AI model         |
#                                 |
#                                 |
#                                 |
#                                 |
#                                 |
#                                 |
#
# -*--*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*-*#

# ---- Builder Stage ----
# This stage installs dependencies into a clean location.
#
# Base is RHEL9 UBI rather than Debian slim. Debian trixie ships perl-base with
# five criticals Debian has declined to fix ("postponed") plus a glibc scanf
# overflow marked <no-dsa>; UBI9 has no perl at all and glibc 2.34 under Red
# Hat's patch cadence. UBI is still glibc, so torch's manylinux_2_28 wheels
# (which have no musl build and no sdist) resolve exactly as before — that is
# why an Alpine base was never an option for this image.
FROM registry.access.redhat.com/ubi10/python-312-minimal@sha256:4f06014b257723c97ee6f4cc2b422b24a60c986c360b38756d0853bac1bb7e5d AS builder

USER 0
WORKDIR /app

# Runtime libraries the post-install guards below need at build time. opencv is
# swapped for its headless build further down, so the GL/X11 stack it used to
# link against (mesa-libGL, libxcb, libXext, libSM, libICE) is not installed.
RUN microdnf install -y \
    libgomp \
    glib2 \
 && microdnf clean all

# Install uv, our build tool
RUN pip install --no-cache-dir uv

# Copy project file and app code for building
COPY pyproject.toml uv.lock ./
COPY ./app ./app

# Install ALL dependencies from uv.lock, not a fresh resolve of pyproject.toml.
# A fresh resolve floats every package to the newest release: the 1.4.1 build
# pulled ~100 versions the lock never had (pandas 3, opencv 5 headless-only,
# google-cloud-aiplatform 2) and broke the opencv swap below. --inexact keeps
# what the base venv already holds (pip, uv itself).
#
# Target /opt/app-root explicitly. UV_SYSTEM_PYTHON, which this used to set,
# resolves to the 3.12 under /usr on this base, while `python3` on PATH is the
# venv at /opt/app-root — so the install landed somewhere nothing imports from,
# and the final stage copies /opt/app-root. VENV is used by every uv call below.
ENV VENV=/opt/app-root/bin/python3
# Docling v2 pulls layout/table weights via Hugging Face — pin cache path for reproducible COPY.
ENV HF_HOME=/root/.cache/huggingface
RUN mkdir -p "${HF_HOME}"
RUN UV_PROJECT_ENVIRONMENT=/opt/app-root uv sync --frozen --no-dev --inexact --no-cache

# Swap opencv-python for opencv-python-headless at the same version. The GUI
# build links against mesa-libGL, and mesa drags libX11, llvm-libs and the
# rust/node crates bundled in mesa-dri-drivers into the image — the 2026-09-24
# Xray export flagged libX11 CVE-2026-88806 (High) and rustls-webpki
# CVE-2026-93599 (High) there, with no Red Hat fix at any version. Nothing here
# opens a window: cv2 is imported by docling-ibm-models (layout, tableformer),
# transformers and pymupdf for array/image work only, which headless provides
# under the same `cv2` module name.
#
# To restore the GUI build, delete this block and put mesa-libGL, libxcb,
# libXext, libSM and libICE back in both microdnf installs.
RUN CV=$($VENV -c "import importlib.metadata as m; print(m.version('opencv-python'))") \
 && uv pip uninstall --python $VENV opencv-python \
 && uv pip install --python $VENV --no-cache-dir "opencv-python-headless==$CV" \
 && $VENV -c "import importlib.util as u, cv2, docling_ibm_models; \
      assert u.find_spec('cv2') is not None; \
      import importlib.metadata as m; \
      names = {d.metadata['Name'].lower() for d in m.distributions()}; \
      assert 'opencv-python' not in names, 'GUI opencv still present'; \
      print('opencv headless', cv2.__version__)"

# Drop rapidocr, the OCR engine. Nothing here calls it: no module imports it,
# every pipeline sets do_ocr=False, and the one way in was DOCLING_DO_OCR=true,
# which is off by default and was never viable for this corpus anyway since
# rapidocr ships no Hebrew model. Setting it true now raises at convert time
# rather than silently mis-reading Hebrew.
#
# Scope is rapidocr only. opencv (now headless, see above) and onnxruntime
# stay — onnxruntime is used by the Excel path, and docling-ibm-models imports cv2.
#
# To restore OCR, delete this block.
RUN uv pip uninstall --python $VENV rapidocr rapidocr-onnxruntime 2>/dev/null; \
    $VENV -c "import importlib.util as u, docling, onnxruntime; \
      assert u.find_spec('rapidocr') is None, 'rapidocr still present'; \
      import cv2; \
      print('rapidocr removed; docling + onnxruntime + cv2 intact')"

# Drop accelerate. CVE-2026-69112 (High) is a path traversal in its checkpoint
# loaders, and 1.14.0 is the newest release — the advisory names no fixed
# version, so removal is the only remediation available.
#
# Nothing here needs it: no module imports it, and every requirement on it is
# guarded by an extra (transformers' torch/serving/dev, docling's all/
# models-local/models-vlm-inline), none of which this image installs. It is for
# multi-device dispatch of locally-loaded weights; the VLM converters send
# that work to the LLM factory instead, and docling's layout/table models run
# through onnxruntime.
#
# Verified before removal: docling's DocumentConverter builds, and app.api.main,
# app.converters.vlm and app.workers.worker all import, with it absent.
#
# To restore local-weight dispatch, delete this block.
RUN uv pip uninstall --python $VENV accelerate 2>/dev/null; \
    $VENV -c "import importlib.util as u, docling, transformers, onnxruntime; \
      assert u.find_spec('accelerate') is None, 'accelerate still present'; \
      print('accelerate removed; docling + transformers + onnxruntime intact')"

# Drop pymupdf's command-line entry point. CVE-2026-82035 (High) is a path
# traversal in extract_objects() in src/__main__.py: the output filename is built
# by joining a document-controlled BaseFont name onto the output directory with
# no stripping of separators or dot-dot, so a crafted PDF makes `pymupdf extract`
# write anywhere the process can reach. 1.28.2 is the newest release and carries
# it; the fix exists only as an unreleased upstream commit (b2c8f3a).
#
# The library itself stays — three call sites need it (converters/dbank.py,
# converters/vlm.py, workers/worker.py) and pymupdf4llm sits on top of it. All of
# them go through Document()/to_markdown(); none runs `python -m pymupdf`, which
# is the only way into __main__. Removing that one file removes the vulnerable
# code and leaves every path this service uses untouched.
#
# Drop this block once a pymupdf release carries b2c8f3a.
RUN $VENV -c "import pathlib, pymupdf; \
      pathlib.Path(pymupdf.__file__).parent.joinpath('__main__.py').unlink(missing_ok=True)" \
 && $VENV -c "import importlib.util as u, pymupdf, pymupdf4llm; \
      assert u.find_spec('pymupdf.__main__') is None, 'pymupdf CLI still present'; \
      print('pymupdf CLI entry point removed; pymupdf + pymupdf4llm intact')"

# Drop the parts of torch that only building or testing torch needs (~190 MB unpacked):
# its own tests, the C++ headers and the test programs in bin/. torch_shm_manager stays:
# without it `import torch` fails. Here in the builder, so they never reach a layer of
# the final image.
RUN $VENV -c "import importlib.util as u, pathlib, shutil; \
      t = pathlib.Path(u.find_spec('torch').submodule_search_locations[0]); \
      shutil.rmtree(t / 'test'); \
      shutil.rmtree(t / 'include'); \
      [shutil.rmtree(p) if p.is_dir() else p.unlink() \
       for p in (t / 'bin').iterdir() if p.name != 'torch_shm_manager']" \
 && $VENV -c "import torch, torchvision, transformers, docling; \
      print('torch', torch.__version__, 'without tests, headers and test programs')"

# Bake docling's models into the image (layout + table structure, WITHOUT OCR).
# This used to only construct a DocumentConverter, which since docling 2.x loads
# models lazily on the first convert — so it downloaded nothing, the image shipped
# an empty cache, and in an air-gapped cluster every PDF failed with "ConnectError:
# Name or service not known" fetching docling-layout-heron from the HF Hub.
# The models go to a fixed path read through DOCLING_ARTIFACTS_PATH (set in the
# runtime stage), NOT the HF cache: the charts point HF_HOME at the project volume,
# which would hide anything baked under the image's HF cache.
RUN $VENV -c "\
from pathlib import Path; \
from docling.utils.model_downloader import download_models; \
download_models(output_dir=Path('/opt/docling-models'), with_layout=True, \
    with_tableformer=True, with_code_formula=False, with_picture_classifier=False, \
    with_rapidocr=False); \
print('Docling models baked into /opt/docling-models (layout + table, without OCR)'); \
"

# The downloader also fetches the layout model's ONNX copy (164 MB), which only docling's
# onnxruntime engine reads; docling's default, and ours, is the torch copy. Drop it, then
# convert a page offline: if a docling upgrade changes the default, the build fails here.
RUN $VENV -c "import shutil; \
      shutil.rmtree('/opt/docling-models/docling-project--docling-layout-heron-onnx')" \
 && DOCLING_ARTIFACTS_PATH=/opt/docling-models HF_HUB_OFFLINE=1 $VENV -c "\
import pymupdf; \
from docling.datamodel.base_models import InputFormat; \
from docling.datamodel.pipeline_options import PdfPipelineOptions; \
from docling.document_converter import DocumentConverter, PdfFormatOption; \
d = pymupdf.open(); d.new_page().insert_text((72, 72), 'layout check'); d.save('/tmp/check.pdf'); \
o = PdfPipelineOptions(do_ocr=False); \
c = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=o)}); \
assert 'layout check' in c.convert('/tmp/check.pdf').document.export_to_markdown(); \
print('ONNX layout copy removed; docling converts a page offline'); \
"

# Bake the docling_hybrid chunker's tokenizer (tokenizer files only, ~25 MB — not the
# 512 MB model weights, which chunking never loads). The chunker maps the Hub id a space
# names to this copy (MARKDOWN_TOKENIZERS_DIR), so an air-gapped cluster never fetches it.
RUN $VENV -c "\
from huggingface_hub import snapshot_download; \
snapshot_download('minishlab/potion-multilingual-128M', \
    local_dir='/opt/hf-tokenizers/minishlab--potion-multilingual-128M', \
    allow_patterns=['tokenizer.json', 'tokenizer_config.json', 'special_tokens_map.json', \
                    'vocab.txt', 'config.json']); \
print('docling_hybrid tokenizer baked: minishlab/potion-multilingual-128M'); \
"

# Bundle whatever landed under /root/.cache (HF hub, docling, etc.) for the runtime stage.
RUN mkdir -p /export/root-cache && \
    if [ -d /root/.cache ]; then cp -a /root/.cache/. /export/root-cache/; else true; fi


# ---- Final Stage ----
# This stage creates the final, small, production-ready image.
# Runtime root: ubi-micro plus only what the app needs at runtime, installed from the
# UBI 10 repositories into a copy of ubi-micro's own root. The running image has no
# package manager, no rpm and no pip — about half the OS packages of python-312-minimal,
# so half the scanner rows, and nothing a shell in the container could install with.
# Every build installs the newest errata (no cached update layer); OS_UPDATE_DATE
# (build-and-push.sh passes the date) forces the layer to rebuild daily.
# python3-pip-wheel only feeds ensurepip and bundles pip/urllib3/requests that Xray flags.
FROM registry.access.redhat.com/ubi10/ubi-micro@sha256:2ad0f98cb13160c4773c945ef93f88b25831c7f27cd3780d72a7e78b210ea72b AS micro
FROM registry.access.redhat.com/ubi10/ubi@sha256:73ea54bfbfb586075bd3d45df6483a7f68875233c8cc7cebcf9b2bb42306c308 AS rootfs
COPY --from=micro / /mnt/rootfs
ARG OS_UPDATE_DATE=
RUN dnf -y --installroot /mnt/rootfs --releasever 10 --nodocs \
      --setopt install_weak_deps=false --setopt reposdir=/etc/yum.repos.d \
      install python3 libstdc++ libgomp glib2 \
 && dnf -y --installroot /mnt/rootfs --releasever 10 --setopt reposdir=/etc/yum.repos.d upgrade \
 && rpm --root /mnt/rootfs -e --nodeps python3-pip-wheel \
 && dnf --installroot /mnt/rootfs clean all \
 && rm -rf /mnt/rootfs/var/cache/dnf /mnt/rootfs/var/cache/libdnf5 /mnt/rootfs/var/log/dnf* \
 && cd /mnt/rootfs/opt && mkdir -p app-root/bin app-root/lib/python3.12/site-packages app-root/src \
 && ln -s lib app-root/lib64 \
 && ln -s /usr/bin/python3.12 app-root/bin/python3.12 \
 && ln -s python3.12 app-root/bin/python3 && ln -s python3.12 app-root/bin/python \
 && printf 'home = /usr/bin\ninclude-system-site-packages = false\n' > app-root/pyvenv.cfg \
 && chown -R 1001:0 app-root && chmod -R g=u app-root

FROM micro
COPY --from=rootfs /mnt/rootfs/ /
ENV PATH=/opt/app-root/bin:/usr/local/bin:/usr/bin:/usr/local/sbin:/usr/sbin \
    HOME=/opt/app-root/src \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=UTF-8

USER 0

# Copy the installed packages from the builder stage. This is the key to a small image.
COPY --from=builder /opt/app-root/lib/python3.12/site-packages /opt/app-root/lib/python3.12/site-packages
# Only the console script the CMD launches. The old `COPY /usr/local/bin` swept
# uv and pip along with it, and shipping those is what put their advisories in
# the scan; nothing at runtime invokes either.
COPY --from=builder /opt/app-root/bin/uvicorn /opt/app-root/bin/uvicorn
RUN rm -rf /opt/app-root/lib64/python3.12/site-packages/pip \
           /opt/app-root/lib64/python3.12/site-packages/pip-*.dist-info \
           /opt/app-root/bin/pip*

# UBI already provides uid 1001, gid 0, so there is no user to create — only a
# home to place. This still has to precede the cache COPY for the reason it
# always did: a directory that already exists is not re-chowned, which once left
# the cache root-owned and killed docling's HF download with EACCES on hub/.
# Group-writable so an arbitrary GKE UID can still write there. The rapidocr
# models directory that used to be pre-created 777 went with rapidocr itself.
RUN mkdir -p /home/appuser && chown 1001:0 /home/appuser && chmod g=u /home/appuser

# docling's models, baked in the builder; DOCLING_ARTIFACTS_PATH makes docling load
# them from here and never from the network (see the builder step).
COPY --from=builder --chown=1001:0 /opt/docling-models /opt/docling-models
ENV DOCLING_ARTIFACTS_PATH=/opt/docling-models
COPY --from=builder --chown=1001:0 /opt/hf-tokenizers /opt/hf-tokenizers
ENV MARKDOWN_TOKENIZERS_DIR=/opt/hf-tokenizers

# litellm (VLM fallback) would fetch its model cost map from GitHub at import.
ENV LITELLM_LOCAL_MODEL_COST_MAP=True \
    LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS=True

# Copy pre-downloaded caches (HF / docling artifacts from builder)
COPY --from=builder --chown=1001:0 /export/root-cache/ /home/appuser/.cache/

# Match builder: docling uses Hugging Face hub for weights. The directory has to
# be writable by appuser — docling resolves weights lazily on first convert and
# writes them here, so a read-only cache fails every conversion, not just a cold one.
ENV HF_HOME=/home/appuser/.cache/huggingface
RUN mkdir -p "${HF_HOME}" && chown -R 1001:0 /home/appuser/.cache && chmod -R g=u /home/appuser/.cache

# This image has no C++ toolchain (slim base, no build-essential), and torch's
# inductor backend shells out to g++. Leaving dynamo on makes docling's layout
# model fail with InvalidCxxCompiler instead of falling back to eager.
ENV TORCHDYNAMO_DISABLE=1

# The OCR engine is uninstalled from this image (see the builder stage), so this
# is pinned off rather than left to worker.py's default. Flipping it true does
# not enable OCR — it makes docling raise on the first convert.
ENV DOCLING_DO_OCR=false


USER 1001
WORKDIR /home/appuser/app

# Copy the application code into the container
COPY --chown=1001:0 ./app /home/appuser/app

# Platform shared libs — only shared.llm_factory + shared.utils and their import-time
# dependencies (async_utils, connector_credentials, request_context, secret_box).
# Needed by app/converters/vlm.py (vision via the LLM factory) and app/workers/worker.py.
# shared/db is deliberately not vendored: connector_credentials reaches it through a
# guarded lazy import that falls back to the global connector credentials.
#
# REQUIRED, and copied by its plain name. It used to be an optional `./share[d]/` glob;
# the enterprise CI builds with the legacy (non-BuildKit) builder, which silently
# matches nothing for that glob, so every enterprise image since 1.2.9 shipped without
# shared/ and answered each storage-key /convert — the only kind the templates send —
# with 503, while /health and the upload test passed. A build without shared/ now fails
# at this COPY; vendor it first (make vendor-markdown-shared, or the enterprise sync).
# The check below catches a partial copy: it imports every shared.* module app/ imports,
# lazy ones included (1.4.8.2 reached enterprise without shared/space_llm.py and its VLM
# calls answered 503 while this step only checked file_storage and llm_factory).
COPY --chown=1001:0 ./shared/ /home/appuser/shared/
RUN cd /home/appuser && python -m app.shared_check

# Set PYTHONPATH so 'app' and 'shared' modules can be found
ENV PYTHONPATH=/home/appuser

# Expose the port the app runs on
EXPOSE 8000

# Specify the command to run on container startup
CMD ["sh", "-c", "exec uvicorn app.api.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
