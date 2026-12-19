FROM python:3.15-alpine3.24

# Update all available packages to mitigate vulnerabilities
RUN apk upgrade --update --no-cache --available

# - https://security.snyk.io/vuln/SNYK-ALPINE324-BUSYBOX-24446377
# - https://security.snyk.io/vuln/SNYK-ALPINE324-BUSYBOX-24446379
# - https://security.snyk.io/vuln/SNYK-ALPINE324-BUSYBOX-24543482
# - https://security.snyk.io/vuln/SNYK-ALPINE324-BUSYBOX-24543484
# - https://security.snyk.io/vuln/SNYK-ALPINE324-BUSYBOX-24543483
RUN apk update && \
    apk add --no-cache 'busybox>=1.37.0-r35'
# - https://security.snyk.io/vuln/SNYK-ALPINE324-SQLITE-24443809
RUN deps="$(apk info -R .python-rundeps | grep -v -e 'depends on:' -e sqlite -e '^$')" && \
    apk add --no-cache --virtual .python-rundeps-nosqlite $deps && \
    apk del --no-cache .python-rundeps sqlite-libs

ENV PYTHONUNBUFFERED=1

WORKDIR /usr/src/app

COPY dist/sigenergy2mqtt*.whl .
RUN pip install --root-user-action=ignore --break-system-packages --no-cache-dir ./sigenergy2mqtt*.whl

EXPOSE 8502

HEALTHCHECK --interval=30s --timeout=5s --start-period=45s --retries=3 \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8502/health', timeout=4)"

CMD [ "sigenergy2mqtt" ]
