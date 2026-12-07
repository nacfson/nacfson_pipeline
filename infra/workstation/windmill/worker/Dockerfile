FROM hashicorp/terraform:1.17.2 AS terraform

FROM ghcr.io/windmill-labs/windmill:1.901.0

COPY --from=terraform /bin/terraform /usr/local/bin/terraform

RUN mkdir -p -m 777 /var/lib/windmill-plans \
    && terraform version
