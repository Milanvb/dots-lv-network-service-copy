FROM python:3.14
# If needed you can use the official python image (larger memory size)
#FROM python:3.9.0

RUN mkdir /app/
WORKDIR /app

COPY src/lvnetworkservice ./src/lvnetworkservice
COPY pyproject.toml ./
COPY README.md ./
COPY requirements.txt ./
COPY ./src/lvnetworkservice/LineCode.dss ./
COPY ./src/lvnetworkservice/XFMRCode.dss ./
RUN pip install -r requirements.txt
RUN pip install ./
RUN mkdir /opt/helics && curl -fsSL https://github.com/GMLC-TDC/HELICS/releases/download/v3.7.1/Helics-shared-3.7.1-Linux-x86_64.tar.gz | tar -xz --strip-components=1 -C /opt/helics
ENV PYHELICS_INSTALL=/opt/helics
ENTRYPOINT ["python3", "src/lvnetworkservice/lvnetworkservice.py"]
