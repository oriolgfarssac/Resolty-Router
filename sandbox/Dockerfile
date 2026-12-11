FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
      poppler-utils tesseract-ocr fonts-liberation \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir --only-binary=:all: \
      openpyxl==3.1.5 XlsxWriter==3.3.4 python-calamine==0.10.0 \
      python-docx==1.2.0 python-pptx==1.0.2 pypdf==6.21.4 \
      reportlab==4.4.10 pillow==13.0.0 duckdb==2.0.1 matplotlib==3.11.2

COPY sandbox/runner.py /usr/local/lib/resolty-runner.py
ENTRYPOINT ["python", "-I", "/usr/local/lib/resolty-runner.py"]
