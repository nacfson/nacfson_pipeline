FROM --platform=$BUILDPLATFORM golang:1.22-alpine AS builder

ARG TARGETOS
ARG TARGETARCH

WORKDIR /src

COPY go.mod ./
COPY cmd/ cmd/
COPY internal/ internal/

RUN CGO_ENABLED=0 GOOS=${TARGETOS} GOARCH=${TARGETARCH} go build \
    -ldflags="-w -s" \
    -o /bin/blog-content-mirror \
    ./cmd/blog-content-mirror

FROM gcr.io/distroless/static:nonroot

WORKDIR /
COPY --from=builder /bin/blog-content-mirror /blog-content-mirror

USER 65532:65532

EXPOSE 9090

ENTRYPOINT ["/blog-content-mirror"]
