FROM alpine:3.23
RUN apk add --no-cache python3 py3-yaml docker-cli coreutils ca-certificates tini openssl \
    && addgroup -g 10001 collector && adduser -S -u 10001 -G collector collector \
    && mkdir -p /var/lib/logivelle-agent && chown collector:collector /var/lib/logivelle-agent
COPY --chmod=755 agent.py managed.py launcher.py /opt/logivelle/
USER 10001:10001
ENTRYPOINT ["/sbin/tini","--","python3","-u","/opt/logivelle/launcher.py"]
CMD ["--stdin"]
