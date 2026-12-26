FROM alpine:3.23 AS verifier
RUN apk add --no-cache wget ca-certificates coreutils tar
COPY verifier.sh /tmp/
RUN sh /tmp/verifier.sh /tmp

FROM alpine:3.23
RUN apk add --no-cache python3 py3-yaml py3-cryptography openssl docker-cli coreutils ca-certificates tini \
    && openssl list -signature-algorithms | grep -q ML-DSA-65 \
    && addgroup -g 10001 collector && adduser -S -u 10001 -G collector collector \
    && mkdir -p /var/lib/logivelle-agent && chown collector:collector /var/lib/logivelle-agent
COPY --from=verifier /tmp/gh /opt/logivelle/gh
COPY LICENSE trusted-root.jsonl /opt/logivelle/
COPY --chmod=755 agent.py managed.py launcher.py /opt/logivelle/
USER 10001:10001
ENTRYPOINT ["/sbin/tini","--","python3","-u","/opt/logivelle/launcher.py"]
CMD ["--stdin"]
